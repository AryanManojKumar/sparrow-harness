"""The office's half of the vault: with a vault, no ElevenLabs key is needed here,
and every request is stamped. The break-in tests are in cloudflare/vault/test."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from PIL import Image

from sparrow import eleven, gateway, preflight, providers, vault

HERE = Path(__file__).resolve().parents[2] / "cloudflare" / "vault"
SECRET = "ab" * 32


@pytest.fixture(autouse=True)
def with_a_vault(monkeypatch):
    for name in ("ELEVENLABS_API_KEY", "elevenlabs", "BACKUP_LLM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPARROW_VAULT_URL", "https://vault.example")
    monkeypatch.setenv("SPARROW_VAULT_SECRET", SECRET)
    monkeypatch.setitem(providers._backup, "client", None)
    monkeypatch.setitem(providers._backup, "rest", 0.0)


def test_both_sides_agree_on_a_stamp():
    v = json.loads((HERE / "test" / "vectors.json").read_text(encoding="utf-8"))
    made = vault.stamp(v["method"], v["path"], v["body"].encode(), now=v["time"], nonce=v["nonce"])
    assert made["x-sparrow-stamp"] == v["stamp"]


def test_the_secret_is_never_in_a_request_and_no_stamp_repeats():
    a, b = (vault.stamp("POST", "/image", b"{}") for _ in range(2))
    assert SECRET not in json.dumps(a) and a["x-sparrow-nonce"] != b["x-sparrow-nonce"]


def test_a_short_secret_is_refused(monkeypatch):
    monkeypatch.setenv("SPARROW_VAULT_SECRET", "short")
    with pytest.raises(RuntimeError, match="SPARROW_VAULT_SECRET"):
        vault.stamp("GET", "/image/x")


def test_the_text_route_sends_a_stamp_and_no_key():
    req = httpx.Request("POST", "https://vault.example/text/chat/completions", content=b"{}",
                        headers={"authorization": "Bearer something"})
    sent = next(vault.Auth().auth_flow(req))
    assert "authorization" not in sent.headers and sent.headers["x-sparrow-stamp"]
    up = gateway.backup_upstream("gpt-x")
    assert up.base == "https://vault.example/text" and up.headers == {} and up.auth


def test_preflight_wants_the_key_gone_once_there_is_a_vault():
    env = {"SPARROW_PROVIDER": "azure", "SPARROW_VAULT_URL": "https://v.example",
           "SPARROW_VAULT_SECRET": SECRET}
    said = {m.what for m in preflight.office_process(env)}
    assert not said & {"isolation", "SPARROW_VAULT_URL", "SPARROW_VAULT_SECRET", "ELEVENLABS_API_KEY"}
    bad = {**env, "SPARROW_VAULT_URL": "http://v.example", "SPARROW_VAULT_SECRET": "x", "elevenlabs": "k"}
    assert {"isolation", "SPARROW_VAULT_URL", "SPARROW_VAULT_SECRET"} <= {
        m.what for m in preflight.office_process(bad)}


@pytest.mark.skipif(not (HERE / "node_modules").is_dir() or not shutil.which("node"),
                    reason="needs `pnpm install` in cloudflare/vault")
def test_against_the_real_worker(monkeypatch):
    engine = subprocess.Popen(["node", "test/engine.mjs"], cwd=HERE, stdout=subprocess.PIPE,
                              text=True, env={**os.environ, "TEST_SECRET": SECRET})
    try:
        where = engine.stdout.readline().strip().rstrip("/")
        monkeypatch.setenv("SPARROW_VAULT_URL", where)
        monkeypatch.setattr(eleven, "_fetch", lambda url: url.encode())
        monkeypatch.setattr(eleven, "POLL_INTERVAL", 0)
        loaf = b"\x89PNG"
        assert eleven.generate("a loaf", images=[loaf]) == b"https://cdn.example/loaf.png"
        assert eleven.motion("steam", negative_prompt="text", seed=4) == b"https://cdn.example/loaf.png"
        eleven.generate("another")
        with pytest.raises(eleven.ElevenError, match="429"):
            eleven.generate("one too many")
        assert httpx.post(f"{where}/image", json={}).status_code == 401
        stream = providers.backup_client().chat.completions.create(
            model="gpt-x", messages=[{"role": "user", "content": "hi"}], stream=True)
        assert len(list(stream)) == 1
    finally:
        engine.kill()
        engine.wait()


def _picture(mode: str, size=(2400, 1500)) -> bytes:
    """Noise, the hardest thing to make small."""
    im = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))
    buf = io.BytesIO()
    im.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


@pytest.mark.parametrize("mode, mime", [("RGB", "image/jpeg"), ("RGBA", "image/png")])
def test_a_large_reference_is_made_small_enough_for_the_vault(mode, mime):
    said, small = eleven._reference(_picture(mode))
    with Image.open(io.BytesIO(small)) as im:
        assert (said, len(small) <= eleven.REFERENCE_BYTES) == (mime, True)
        assert im.mode == mode and im.width / im.height == pytest.approx(1.6, abs=0.01)


def test_a_small_reference_is_sent_as_it_is():
    logo = _picture("RGBA", (40, 40))
    assert eleven._reference(logo) == ("image/png", logo)
