"""The office's side of the vault (`cloudflare/vault`), which holds the ElevenLabs key.

With SPARROW_VAULT_URL set, this machine has no ElevenLabs key at all: it asks the
vault, and the vault asks ElevenLabs. Every request carries a stamp made from a
shared secret (SPARROW_VAULT_SECRET) that never travels itself. The stamp covers
the time, a one-time number, the path and the whole body, so a copied request
cannot be sent twice or changed.

`cloudflare/vault/src/stamp.js` is the other half, and `test/vectors.json` there
holds a stamp both must agree on.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import urlsplit

import httpx

SECRET_MIN = 64


def url() -> str:
    """The vault's address, or "" when this machine uses a key of its own."""
    return os.environ.get("SPARROW_VAULT_URL", "").strip().rstrip("/")


def _secret(given: str | None) -> bytes:
    s = given if given is not None else os.environ.get("SPARROW_VAULT_SECRET", "").strip()
    if len(s) < SECRET_MIN:
        raise RuntimeError(f"SPARROW_VAULT_SECRET is not set ({SECRET_MIN}+ characters)")
    return s.encode()


def stamp(method: str, path: str, body: bytes = b"", *, now: int | None = None,
          nonce: str | None = None, secret: str | None = None) -> dict[str, str]:
    """The headers that make one request genuine. New ones for every attempt.
    `secret`: another door's, which must never be the vault's (`sleeper`)."""
    when = str(int(time.time()) if now is None else now)
    nonce = nonce or secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    signed = "\n".join(("v1", method, path, when, nonce, body_hash)).encode()
    return {"x-sparrow-time": when, "x-sparrow-nonce": nonce, "x-sparrow-body": body_hash,
            "x-sparrow-stamp": hmac.new(_secret(secret), signed, hashlib.sha256).hexdigest()}


def headers(method: str, full_url: str, body: bytes | None) -> dict[str, str]:
    return stamp(method, urlsplit(full_url).path, body or b"")


class Auth(httpx.Auth):
    """Stamps whatever an httpx client sends: the text route's two callers."""
    requires_request_body = True

    def auth_flow(self, request: httpx.Request):
        request.headers.pop("authorization", None)      # there is no key to send
        request.headers.update(stamp(request.method, request.url.raw_path.decode(),
                                     request.content))
        yield request
