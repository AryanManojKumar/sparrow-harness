"""Who is calling, and what they may do to which project.

The office never sees a password or a session cookie. The console's server
(Next.js) holds the user's Auth0 session in an encrypted cookie and forwards
each request here with the user's access token as `Authorization: Bearer …`.
This module checks that token — Auth0's signature, this API as the audience,
not expired — and turns it into a `User`. It keeps no state: every request
carries everything needed to decide it, which is what makes the API stateless.

Why the office checks at all, when the proxy already did: the proxy can have
a bug, and something else on the box may one day call the office directly.
Each layer refuses on its own (defence in depth), and the token is also the
only way the office learns WHICH user is asking — which ownership needs.

Fails closed. With no Auth0 settings the API answers 503 to everything rather
than letting anyone in; local development without Auth0 has to say so
explicitly with SPARROW_AUTH=off.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import jwt
from fastapi import HTTPException, Request

# The one permission that spends money: creating projects, starting runs,
# studio turns, model-written suggestions. Granted per user in Auth0 (RBAC on
# the API, "Add Permissions in the Access Token" on), or to everyone who signs
# in with SPARROW_ANYONE_BUILDS=on. Otherwise everyone else can only look.
BUILD = "build:sites"

# What a project id may be. The same rule as the workshop's (`store.valid_pid`)
# and the console's `slugify`: a project id becomes a directory name, so
# anything else — `..`, a slash, a drive letter — is a path out of `projects/`.
PID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

# Who owns a project, written when it is created: `{"owner": sub, "public_read": bool}`.
ACCESS_FILE = "access.json"


@dataclass(frozen=True)
class User:
    sub: str                        # Auth0's stable user id, e.g. "google-oauth2|1047…"
    permissions: frozenset[str]

    @property
    def can_build(self) -> bool:
        return not is_blocked(self.sub) and (BUILD in self.permissions or anyone_builds())


def anyone_builds() -> bool:
    """Whether signing in is enough to build. Off unless switched on in so many
    words: a typo must not open the operator's wallet. What strangers may then
    spend is held by the daily caps (`limits`)."""
    return os.environ.get("SPARROW_ANYONE_BUILDS", "").strip().lower() in {"1", "true", "on"}


def is_blocked(sub: str) -> bool:
    """Accounts that may not build or change anything, whatever else they were
    granted. They can still sign in and look at their own sites."""
    names = os.environ.get("SPARROW_BLOCKED_USERS", "").split(",")
    return sub in {n.strip() for n in names if n.strip()}


# Local development without Auth0. Owns everything, may do anything — the
# single-operator mode this API had before auth existed.
LOCAL = User(sub="local|dev", permissions=frozenset({BUILD}))


def auth_disabled() -> bool:
    return os.environ.get("SPARROW_AUTH", "").strip().lower() == "off"


_JWKS: dict[str, jwt.PyJWKClient] = {}


def _jwks_client(domain: str) -> jwt.PyJWKClient:
    """Auth0's public keys, fetched once and cached. Auth0 signs with its
    private key; anyone can check a signature with the public one, so the
    office never asks Auth0 anything per request."""
    if domain not in _JWKS:
        _JWKS[domain] = jwt.PyJWKClient(f"https://{domain}/.well-known/jwks.json",
                                        cache_keys=True, lifespan=3600, timeout=10)
    return _JWKS[domain]


# When Auth0's key set was last re-fetched because a token named a key id we
# did not have. PyJWKClient re-fetches on every unknown `kid`, so a flood of
# junk tokens became a flood of requests from this server to Auth0. A real
# key rotation is rare; once per few minutes is plenty to pick one up.
_LAST_REFRESH: dict[str, float] = {}
REFRESH_EVERY = 300.0


def _signing_key(domain: str, token: str):
    kid = jwt.get_unverified_header(token).get("kid")     # DecodeError on junk
    if not kid:
        raise jwt.InvalidTokenError("the token names no signing key")
    client = _jwks_client(domain)
    keys = {k.key_id: k for k in client.get_signing_keys()}          # cached
    if kid not in keys:
        now = time.monotonic()
        if now - _LAST_REFRESH.get(domain, -REFRESH_EVERY) < REFRESH_EVERY:
            raise jwt.InvalidTokenError("unknown signing key")
        _LAST_REFRESH[domain] = now
        keys = {k.key_id: k for k in client.get_signing_keys(refresh=True)}
        if kid not in keys:
            raise jwt.InvalidTokenError("unknown signing key")
    return keys[kid].key


def _unauthorized(detail: str) -> HTTPException:
    # RFC 6750: a 401 names the scheme, and the error when a token was sent.
    return HTTPException(401, detail, headers={"WWW-Authenticate": 'Bearer realm="sparrow"'})


def verify(token: str) -> User:
    """The token's claims, if and only if Auth0 signed it for this API and it
    has not expired. Anything else raises 401 — or 503 when the keys cannot be
    fetched, because "we could not check" is not "you are not allowed"."""
    domain = os.environ.get("AUTH0_DOMAIN", "").strip().removeprefix("https://").rstrip("/")
    audience = os.environ.get("AUTH0_AUDIENCE", "").strip()
    if not domain or not audience:
        raise HTTPException(503, "sign-in is not configured on this server: set AUTH0_DOMAIN "
                                 "and AUTH0_AUDIENCE, or SPARROW_AUTH=off for local development")
    try:
        key = _signing_key(domain, token)
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(503, "could not reach the sign-in service to check this token")
    except (jwt.PyJWKClientError, jwt.InvalidTokenError):
        raise _unauthorized("the access token is not one this server can verify")
    try:
        claims = jwt.decode(
            token, key,
            # Pinned. Accepting the algorithm the token names is the classic
            # JWT hole: `alg: none`, or HS256 keyed with the public key.
            algorithms=["RS256"],
            audience=audience, issuer=f"https://{domain}/",
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=30,       # clock skew between this box and Auth0
        )
    except jwt.ExpiredSignatureError:
        raise _unauthorized("the access token has expired — sign in again")
    except jwt.InvalidTokenError:
        raise _unauthorized("the access token is not valid for this server")
    perms = claims.get("permissions") or []
    return User(sub=str(claims["sub"]),
                permissions=frozenset(p for p in perms if isinstance(p, str)))


def current_user(request: Request) -> User:
    if auth_disabled():
        return LOCAL
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("sign in first: this request carries no access token")
    return verify(token.strip())


# ── ownership ───────────────────────────────────────────────────────────────

def read_access(project_dir: Path) -> dict:
    """Who owns a project. One written before auth existed has no file; it
    belongs to SPARROW_LEGACY_OWNER (an Auth0 sub) if that is set, and to
    nobody otherwise — unreachable is the safe default, not open."""
    legacy = os.environ.get("SPARROW_LEGACY_OWNER", "").strip() or None
    try:
        data = json.loads((project_dir / ACCESS_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("owner"), str):
            # Made in local development, with sign-in off: it belongs to
            # whoever owns the legacy projects once sign-in is turned on.
            owner = legacy if data["owner"] == LOCAL.sub else data["owner"]
            return {"owner": owner, "public_read": bool(data.get("public_read"))}
    except (OSError, ValueError):
        pass
    return {"owner": legacy, "public_read": False}


def write_access(project_dir: Path, owner: str, public_read: bool = False) -> None:
    (project_dir / ACCESS_FILE).write_text(
        json.dumps({"owner": owner, "public_read": public_read}, indent=2), encoding="utf-8")


def may_read(user: User, project_dir: Path) -> bool:
    if user is LOCAL:
        return True
    access = read_access(project_dir)
    return access["owner"] == user.sub or access["public_read"]


def is_owner(user: User, project_dir: Path) -> bool:
    return user is LOCAL or read_access(project_dir)["owner"] == user.sub
