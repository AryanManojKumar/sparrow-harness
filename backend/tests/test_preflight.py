"""The machine check: what a lock file cannot install must not go missing quietly.

- a setting left as its template hint counts as not set
- a missing ffmpeg is reported, but does not stop the services; a missing key does
- a public server with sign-in off, or a workshop holding the office's keys, is refused
- findings never contain a value
- the startup report is sent once per change, not on every restart
"""
from __future__ import annotations

import pytest

from sparrow import alerts, preflight

ENV = {"SPARROW_PROVIDER": "azure", "AZURE_APIM_KEY": "azure-key-value", "GATEWAY_SECRET": "g" * 32,
       "AZURE_APIM_BASE_URL": "https://x.example", "WORKSHOP_TOKEN": "w" * 32,
       "AUTH0_DOMAIN": "d", "AUTH0_AUDIENCE": "a", "ELEVENLABS_API_KEY": "e",
       "SPARROW_ALERT_WEBHOOK": "https://discord.test/hook", "SPARROW_DAILY_SPEND_USD": "20", "SPARROW_MONTHLY_SPEND_USD": "100",
       "SPARROW_PREVIEW_URL": "https://sparrow-sites.example.net"}
WEB = {"AUTH0_DOMAIN": "d", "AUTH0_CLIENT_ID": "c", "AUTH0_CLIENT_SECRET": "s",
       "AUTH0_SECRET": "x", "AUTH0_AUDIENCE": "a", "APP_BASE_URL": "https://sparrow.example"}


@pytest.fixture(autouse=True)
def tools(monkeypatch):
    """A machine with everything on it; a test takes something away."""
    have = {"ffmpeg", "ffprobe", "node", "git", "bwrap"}
    monkeypatch.setattr(preflight.shutil, "which", lambda t: f"/usr/bin/{t}" if t in have else None)
    monkeypatch.setattr(preflight, "_has_chromium", lambda: True)
    monkeypatch.setattr(preflight, "_node_major", lambda: 22)
    monkeypatch.setattr(preflight, "_jail_works", lambda: True)
    return have


def names(found):
    return {m.what for m in found}


def test_a_complete_office_has_nothing_missing():
    assert preflight.office(ENV, WEB) == []


def test_missing_ffmpeg_is_reported_but_does_not_block(tools):
    tools -= {"ffmpeg", "ffprobe"}
    found = preflight.office(ENV, WEB)
    assert names(found) == {"ffmpeg and ffprobe"} and not found[0].required


def test_a_template_hint_is_not_a_value():
    found = preflight.office({**ENV, "AUTH0_DOMAIN": "# your-tenant.eu.auth0.com"}, WEB)
    assert names(found) == {"AUTH0_DOMAIN"} and found[0].required


def test_a_template_placeholder_is_not_a_value():
    env = {**ENV, "AZURE_APIM_BASE_URL": "https://<your-apim-gateway>.azure-api.net/openai/v1"}
    assert names(preflight.office(env, WEB)) == {"AZURE_APIM_BASE_URL"}


def test_only_the_chosen_provider_needs_a_key():
    env = {**ENV, "SPARROW_PROVIDER": "openai", "AZURE_APIM_KEY": ""}
    assert names(preflight.office(env, WEB)) == {"OPENAI_API_KEY"}


def test_a_public_server_with_sign_in_off_is_refused():
    found = preflight.office({**ENV, "SPARROW_AUTH": "off"}, WEB)
    assert any(m.what == "sign-in" and m.required for m in found)


def test_no_spending_cap_and_no_alerts_are_pointed_out():
    found = preflight.office({**ENV, "SPARROW_DAILY_SPEND_USD": "0", "SPARROW_MONTHLY_SPEND_USD": "",
                               "SPARROW_ALERT_WEBHOOK": ""}, WEB)
    assert names(found) == {"SPARROW_DAILY_SPEND_USD", "SPARROW_MONTHLY_SPEND_USD", "SPARROW_ALERT_WEBHOOK"}
    assert not any(m.required for m in found)


def test_findings_never_contain_a_value():
    env = {k: "" if k == "GATEWAY_SECRET" else v for k, v in ENV.items()}
    assert "azure-key-value" not in "".join(m.line() for m in preflight.office(env, {}))


def _workshop_root(tmp_path):
    (tmp_path / "scaffold" / "node_modules").mkdir(parents=True)
    (tmp_path / "backend").mkdir()
    return tmp_path


def test_a_complete_workshop_has_nothing_missing(tmp_path):
    assert preflight.workshop({"WORKSHOP_TOKEN": "w" * 32}, _workshop_root(tmp_path)) == []


def test_the_offices_keys_on_the_workshop_are_refused(tmp_path):
    root = _workshop_root(tmp_path)
    (root / "backend" / ".env").write_text("AZURE_APIM_KEY=x")
    found = preflight.workshop({"WORKSHOP_TOKEN": "w" * 32}, root)
    assert names(found) == {"isolation"} and found[0].required


def test_the_startup_report_is_sent_once_per_change(tools, tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(alerts, "deliver", lambda content, wait=False: sent.append(content))
    state = tmp_path / "logs" / "preflight.json"
    preflight._report(ENV, state)
    assert sent == []
    tools -= {"ffmpeg"}
    preflight._report(ENV, state)
    alerts.reset()                       # a restarted process remembers no alert windows
    preflight._report(ENV, state)
    assert len(sent) == 1 and "ffmpeg" in sent[0]


def test_the_office_starts_with_the_template_left_blank():
    """Every setting `.env.example` ships empty, empty: the import must survive."""
    import os
    import subprocess
    import sys
    template = (preflight.ROOT / "backend" / ".env.example").read_text(encoding="utf-8")
    blank = {line.split("=", 1)[0]: "" for line in template.splitlines()
             if "=" in line and not line.startswith("#")
             and line.split("=", 1)[1].split("#")[0].strip() == ""}
    assert "SPARROW_LOG_LEVEL" in blank
    r = subprocess.run([sys.executable, "-c", "import sparrow.api"], capture_output=True,
                       text=True, timeout=120, env={**os.environ, **blank})
    assert r.returncode == 0, r.stderr[-800:]


def test_rooms_ask_for_their_own_settings_and_not_a_shared_password():
    names = {m.what for m in preflight.office_process({"SPARROW_ROOMS": "azure"})}
    assert "SPARROW_ROOM_ENVIRONMENT" in names and "WORKSHOP_TOKEN" not in names
    assert "SPARROW_ROOMS" in {m.what for m in preflight.office_process({"SPARROW_ROOMS": "dokcer"})}


def test_with_rooms_the_office_needs_no_browser_and_no_jail(monkeypatch):
    monkeypatch.setattr(preflight, "_has_chromium", lambda: False)
    monkeypatch.setattr(preflight, "_jail_works", lambda: False)
    needs = {"Chromium", "a working bwrap jail"}
    assert needs <= names(preflight.office(ENV, WEB))
    assert not needs & names(preflight.office({**ENV, "SPARROW_ROOMS": "azure"}, WEB))


@pytest.mark.parametrize("address, fine", [
    ("postgresql://u:hidden@db.example.com/s?sslmode=require", True),
    ("postgresql://u:hidden@127.0.0.1:5432/s", True),
    ("postgresql://u:hidden@db.example.com/s", False),
    ("postgresql://u:hidden@db.example.com/s?sslmode=prefer", False),
    ("mysql://u:hidden@127.0.0.1/s", False),
])
def test_a_database_elsewhere_must_be_reached_encrypted(address, fine):
    found = [m for m in preflight.office({"DATABASE_URL": address}, {}) if m.what == "DATABASE_URL"]
    assert bool(found) != fine and "hidden" not in str(found)


@pytest.mark.parametrize("on, app, preview, refused", [
    ("on", "http://localhost:3000", "", set()),
    ("", "http://localhost:3000", "", {"APP_BASE_URL", "SPARROW_PREVIEW_URL"}),
    ("on", "https://sparrow.example", "https://sites.example.net", {"SPARROW_PRIVATE_TEST"}),
    ("on", "http://localhost:3000", "https://sites.example.net", {"SPARROW_PRIVATE_TEST"}),
    ("on", "http://localhost.evil.example", "", {"SPARROW_PRIVATE_TEST", "SPARROW_PREVIEW_URL"}),
])
def test_a_private_test_may_use_localhost_and_nothing_else(on, app, preview, refused):
    env = {**ENV, "SPARROW_PRIVATE_TEST": on, "SPARROW_PREVIEW_URL": preview}
    found = preflight.office(env, {**WEB, "APP_BASE_URL": app})
    assert {m.what for m in found if m.required} == refused
