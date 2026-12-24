"""Sign-in, permissions and ownership, with real signed tokens.

These sign RS256 JWTs with a key made for the test and stand in for Auth0's
key endpoint, so everything after "fetch the public key" is the real code:
signature, algorithm, audience, issuer, expiry, permissions, and then which
project a verified user may see. What they hold:

- no token, a bad token, or a token for someone else's API is a 401
- a project you may not read is a 404 indistinguishable from one that does not
  exist, so ids cannot be probed
- looking needs a valid token; spending needs `build:sites`, or the switch
  that lets everyone build, and an account that is not blocked; changing a
  project needs to be its owner
- the server fails closed: no Auth0 settings means nobody gets in
"""
from __future__ import annotations

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from conftest import make_run

DOMAIN = "sparrow-test.eu.auth0.com"
AUDIENCE = "https://api.sparrow.test"
ALICE, BOB = "google-oauth2|alice", "github|bob"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Keys:
    """Stands in for Auth0's /.well-known/jwks.json: one key, id "test", the
    public half of KEY. Counts re-fetches, which junk tokens must not cause."""

    class _Signing:
        key_id = "test"
        key = KEY.public_key()

    refreshes = 0

    def get_signing_keys(self, refresh=False):
        if refresh:
            type(self).refreshes += 1
        return [self._Signing()]


def token(sub=ALICE, perms=("build:sites",), *, key=KEY, alg="RS256", aud=AUDIENCE,
          iss=f"https://{DOMAIN}/", exp_in=600, **extra) -> str:
    now = int(time.time())
    claims = {"sub": sub, "aud": aud, "iss": iss, "iat": now, "exp": now + exp_in,
              "permissions": list(perms), **extra}
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": "test"})


def bearer(tok: str) -> dict[str, str]:
    return {"authorization": f"Bearer {tok}"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    import sparrow.api as api
    from sparrow import auth

    monkeypatch.delenv("SPARROW_AUTH")          # sign-in ON for these tests
    monkeypatch.setenv("AUTH0_DOMAIN", DOMAIN)
    monkeypatch.setenv("AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(auth, "_jwks_client", lambda domain: _Keys())
    monkeypatch.setattr(api, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()

    for pid, owner, shared in [("alices", ALICE, False), ("bobs", BOB, False),
                               ("bobs-demo", BOB, True)]:
        make_run(tmp_path, {"hero": "x"}, pid=pid)
        auth.write_access(tmp_path / "projects" / pid, owner, public_read=shared)
    make_run(tmp_path, {"hero": "x"}, pid="legacy")       # no access.json at all
    yield api
    for d in (api._RUNS, api._LIVE, api._LATEST):
        d.clear()


@pytest.fixture
def client(api):
    return TestClient(api.app)


# ── who ───────────────────────────────────────────────────────────────────

def test_no_token_is_a_401_that_names_the_scheme(client):
    r = client.get("/v1/projects")
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")
    assert r.headers["content-type"].startswith("application/problem+json")


def test_a_valid_token_gets_in(client):
    assert client.get("/v1/projects", headers=bearer(token())).status_code == 200


@pytest.mark.parametrize("bad", [
    pytest.param(dict(exp_in=-120), id="expired"),
    pytest.param(dict(aud="https://someone-elses-api"), id="wrong-audience"),
    pytest.param(dict(iss="https://evil.auth0.com/"), id="wrong-issuer"),
    pytest.param(dict(key=OTHER_KEY), id="signed-by-another-key"),
])
def test_a_token_that_is_not_ours_is_a_401(client, bad):
    r = client.get("/v1/projects", headers=bearer(token(**bad)))
    assert r.status_code == 401, r.text


def test_an_hs256_token_keyed_with_anything_is_refused(client):
    """The classic JWT hole: a server that trusts the token's own `alg` can be
    handed an HMAC token. The algorithm is pinned to RS256."""
    forged = jwt.encode({"sub": ALICE, "aud": AUDIENCE, "iss": f"https://{DOMAIN}/",
                         "iat": int(time.time()), "exp": int(time.time()) + 600,
                         "permissions": ["build:sites"]},
                        "a-shared-secret-of-32-bytes-long!", algorithm="HS256")
    assert client.get("/v1/projects", headers=bearer(forged)).status_code == 401


def test_an_unsigned_token_is_refused(client):
    unsigned = jwt.encode({"sub": ALICE, "aud": AUDIENCE}, None, algorithm="none")
    assert client.get("/v1/projects", headers=bearer(unsigned)).status_code == 401


def test_garbage_in_the_header_is_a_401_not_a_500(client):
    for header in ["Bearer", "Bearer not.a.jwt", "Basic dXNlcjpwYXNz", "bearer   "]:
        r = client.get("/v1/projects", headers={"authorization": header})
        assert r.status_code == 401, header


def test_a_flood_of_unknown_key_ids_refetches_auth0s_keys_once(client, monkeypatch):
    """PyJWKClient re-fetches the key set for every unknown `kid`: junk tokens
    turned into requests from this server to Auth0. Now at most one per window."""
    from sparrow import auth
    monkeypatch.setattr(auth, "_LAST_REFRESH", {})
    _Keys.refreshes = 0
    for i in range(20):
        forged = jwt.encode({"sub": ALICE}, OTHER_KEY, algorithm="RS256",
                            headers={"kid": f"made-up-{i}"})
        assert client.get("/v1/projects", headers=bearer(forged)).status_code == 401
    assert _Keys.refreshes == 1


def test_with_no_auth0_settings_nobody_gets_in(client, monkeypatch):
    """Fails closed: a server deployed without its settings is locked, not open."""
    monkeypatch.delenv("AUTH0_DOMAIN")
    r = client.get("/v1/projects", headers=bearer(token()))
    assert r.status_code == 503 and "AUTH0_DOMAIN" in r.json()["detail"]


def test_health_needs_no_token(client):
    assert client.get("/health").status_code == 200


# ── which projects ────────────────────────────────────────────────────────

def test_the_list_holds_your_projects_and_shared_ones_only(client):
    rows = client.get("/v1/projects", headers=bearer(token())).json()["items"]
    seen = {r["project_id"]: r["owned"] for r in rows}
    assert seen == {"alices": True, "bobs-demo": False}


def test_someone_elses_project_is_a_404_like_one_that_does_not_exist(client):
    theirs = client.get("/v1/projects/bobs", headers=bearer(token()))
    missing = client.get("/v1/projects/nobody-made-this", headers=bearer(token()))
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json()["title"] == missing.json()["title"]


def test_the_preview_is_behind_the_same_check(client):
    assert client.get("/projects/alices/preview/").status_code == 401
    assert client.get("/projects/bobs/preview/", headers=bearer(token())).status_code == 404


def test_a_shared_project_can_be_read_but_not_changed(client):
    h = bearer(token())
    assert client.get("/v1/projects/bobs-demo", headers=h).status_code == 200
    r = client.post("/v1/projects/bobs-demo/runs", headers=h)
    assert r.status_code == 403 and "owner" in r.json()["detail"]


def test_a_project_from_before_sign_in_belongs_to_nobody_by_default(client):
    assert client.get("/v1/projects/legacy", headers=bearer(token())).status_code == 404


def test_the_legacy_owner_setting_claims_them(client, monkeypatch):
    monkeypatch.setenv("SPARROW_LEGACY_OWNER", ALICE)
    assert client.get("/v1/projects/legacy", headers=bearer(token())).status_code == 200
    assert client.get("/v1/projects/legacy", headers=bearer(token(BOB))).status_code == 404


def test_an_id_that_is_a_path_is_a_404(client):
    r = client.get("/v1/projects/..%2F..%2Fetc/assets", headers=bearer(token()))
    assert r.status_code == 404


def test_a_made_up_or_dotted_id_writes_no_log_outside_or_inside_projects(client, tmp_path,
                                                                        monkeypatch):
    """The request log is filed under `projects/<id>/logs/`, and it is written
    before any sign-in check. `..` once put it in `logs/` beside `projects/`,
    and a made-up id created a directory for itself — for anyone."""
    from sparrow import telemetry
    monkeypatch.setattr(telemetry, "ROOT", tmp_path)
    monkeypatch.setattr(telemetry, "LOG_DIR", tmp_path / "shared-logs")
    before = {p.name for p in (tmp_path / "projects").iterdir()}

    client.get("/v1/projects/../x")                       # no token at all
    client.get("/v1/projects/made-up-by-a-stranger/gate")
    client.get("/v1/projects/alices", headers=bearer(token()))

    assert not (tmp_path / "logs").exists(), "a log escaped projects/"
    # `_api` is the shared log for requests about no project, by design.
    assert {p.name for p in (tmp_path / "projects").iterdir()} - {"_api"} == before
    assert (tmp_path / "projects/alices/logs/run.jsonl").is_file(), \
        "a real project still gets its own log"


# ── spending ──────────────────────────────────────────────────────────────

SPENDING = [
    ("post", "/v1/projects/alices/runs", None),
    ("post", "/v1/briefs", {"prompt": "a bakery"}),
    ("post", "/v1/suggestions", {"q": "a bakery"}),
    ("get", "/v1/projects/alices/studio/suggestions", None),
]
NEW_SITE = {"project_id": "fresh", "category": "a", "offering": "b", "audience": "c",
            "tone": "d", "primary_action": "e"}


def _refusals(client, headers) -> list[str]:
    """What each request that spends money is told; all of them must be a 403."""
    said = []
    for method, path, body in SPENDING:
        kw = {"json": body} if body is not None else {}
        r = getattr(client, method)(path, headers=headers, **kw)
        assert r.status_code == 403, (path, r.text)
        said.append(r.json()["detail"])
    return said


@pytest.mark.parametrize("switch", [None, "", "off", "0", "false", "no", "onn"])
def test_a_viewer_can_look_but_not_spend(client, monkeypatch, switch):
    if switch is not None:
        monkeypatch.setenv("SPARROW_ANYONE_BUILDS", switch)
    viewer = bearer(token(ALICE, perms=()))
    assert client.get("/v1/projects/alices", headers=viewer).status_code == 200
    assert all("build:sites" in said for said in _refusals(client, viewer))


def test_with_the_switch_on_anyone_signed_in_builds_but_only_their_own(client, api, monkeypatch):
    monkeypatch.setenv("SPARROW_ANYONE_BUILDS", "on")
    monkeypatch.setattr(api.steps, "make_workspace", lambda run, scaffold: None)
    newcomer = bearer(token("auth0|new", perms=()))
    r = client.post("/v1/projects", json=NEW_SITE, headers=newcomer)
    assert r.status_code == 201, r.text
    assert client.patch("/v1/projects/fresh", json={"public_read": True},
                        headers=newcomer).status_code == 200
    # Other people's: invisible if private, look-only if shared.
    assert client.post("/v1/projects/alices/runs", headers=newcomer).status_code == 404
    assert client.post("/v1/projects/bobs-demo/runs", headers=newcomer).status_code == 403


def test_the_switch_does_not_let_in_someone_who_is_not_signed_in(client, monkeypatch):
    monkeypatch.setenv("SPARROW_ANYONE_BUILDS", "on")
    assert client.post("/v1/projects", json=NEW_SITE).status_code == 401
    assert client.post("/v1/projects", json=NEW_SITE,
                       headers=bearer(token(key=OTHER_KEY))).status_code == 401


@pytest.mark.parametrize("perms", [(), ("build:sites",)])
def test_a_blocked_account_can_look_but_not_build(client, monkeypatch, perms):
    monkeypatch.setenv("SPARROW_ANYONE_BUILDS", "on")
    monkeypatch.setenv("SPARROW_BLOCKED_USERS", f"github|someone, {ALICE} ,")
    alice = bearer(token(ALICE, perms=perms))
    assert client.get("/v1/projects/alices", headers=alice).status_code == 200
    assert all("no longer" in said for said in _refusals(client, alice))
    assert client.post("/v1/projects", json=NEW_SITE, headers=alice).status_code == 403
    # Nobody else is affected.
    assert client.patch("/v1/projects/bobs", json={"public_read": True},
                        headers=bearer(token(BOB, perms=()))).status_code == 200


# ── creating and sharing ──────────────────────────────────────────────────

def test_a_new_project_belongs_to_its_creator(client, api, monkeypatch):
    monkeypatch.setattr(api.steps, "make_workspace", lambda run, scaffold: None)
    brief = {"category": "a", "offering": "b", "audience": "c", "tone": "d",
             "primary_action": "e"}
    r = client.post("/v1/projects", json={"project_id": "fresh", **brief},
                    headers=bearer(token()))
    assert r.status_code == 201, r.text
    assert client.get("/v1/projects/fresh", headers=bearer(token())).status_code == 200
    assert client.get("/v1/projects/fresh", headers=bearer(token(BOB))).status_code == 404


@pytest.mark.parametrize("pid", ["../escape", "a/b", "UPPER", "", "-lead", "x" * 65])
def test_a_project_id_that_is_not_a_plain_name_is_refused(client, api, pid):
    brief = {"category": "a", "offering": "b", "audience": "c", "tone": "d",
             "primary_action": "e"}
    r = client.post("/v1/projects", json={"project_id": pid, **brief},
                    headers=bearer(token()))
    assert r.status_code == 422, pid
    assert not (api.PROJECTS.parent / "escape").exists()


def test_the_owner_can_share_and_then_others_can_look(client):
    assert client.get("/v1/projects/alices", headers=bearer(token(BOB))).status_code == 404
    r = client.patch("/v1/projects/alices", json={"public_read": True}, headers=bearer(token()))
    assert r.status_code == 200
    assert client.get("/v1/projects/alices", headers=bearer(token(BOB))).status_code == 200


def test_only_the_owner_can_share(client):
    r = client.patch("/v1/projects/bobs-demo", json={"public_read": False},
                     headers=bearer(token()))
    assert r.status_code == 403
