"""OAuth persistence, expiry and concurrent redemption without external requests."""

import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from beeper_personal import oauth_store
from beeper_personal.oauth_store import Store

RESOURCE = "https://personal.example.test/mcp"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
SCOPES = ["read", "write", "offline_access"]


class Clock:
    now = 1_700_000_000

    def __call__(self):
        return self.now


def client(cid="app", method="none"):
    return OAuthClientInformationFull(
        client_id=cid,
        client_secret=None if method == "none" else secrets.token_hex(32),
        token_endpoint_auth_method=method,
        redirect_uris=[CALLBACK],
        scope=" ".join(SCOPES),
    )


@pytest.fixture
def db(tmp_path):
    db = Store(tmp_path / "state" / "oauth.db", RESOURCE, Clock())
    db.register(client())
    return db


def params(scopes=SCOPES):
    return AuthorizationParams(
        state=secrets.token_urlsafe(16),
        scopes=scopes,
        resource=RESOURCE,
        code_challenge=secrets.token_urlsafe(32),
        redirect_uri=CALLBACK,
        redirect_uri_provided_explicitly=True,
    )


def grant(db, scopes=SCOPES):
    return db.approve(db.pending("app", params(scopes)), db.pair(), scopes)


def issue(db, scopes=SCOPES):
    return db.exchange("app", grant(db, scopes).code)


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
def test_restart_and_no_plaintext(db, method):
    c = client("private", method)
    db.register(c)
    with pytest.raises(ValueError):
        db.register(c)
    assert db.client("private").client_secret is None
    assert db.client("private", "bad") is None
    assert db.client("app", "bad") is None
    pair, p = db.pair(), params()
    rid = db.pending("private", p)
    saved = db.path.read_bytes()
    db = Store(db.path, RESOURCE, db.clock)
    assert db.client("private", c.client_secret).client_id == "private"
    assert db.request(rid) == ("private", p)
    code = db.approve(rid, pair, SCOPES)
    saved += db.path.read_bytes()
    assert db.code("private", code.code) == code
    assert code.code_challenge == p.code_challenge and code.redirect_uri == p.redirect_uri
    tokens = db.exchange("private", code.code)
    saved += db.path.read_bytes()
    db = Store(db.path, RESOURCE, db.clock)
    access = db.access(tokens.access_token)
    assert access.resource == RESOURCE and access.client_id == "private" and access.scopes == SCOPES
    for value in (c.client_secret, pair, rid, code.code, tokens.refresh_token, tokens.access_token):
        assert value.encode() not in saved


def test_expiry_and_cleanup(db):
    pair = db.pair()
    db.clock.now += 600
    rid = db.pending("app", params())
    with pytest.raises(ValueError):
        db.approve(rid, pair, SCOPES)
    db.clock.now += 300
    assert db.request(rid) is None
    code = grant(db).code
    db.clock.now += 60
    assert db.code("app", code) is None
    with pytest.raises(ValueError):
        db.exchange("app", code)
    t = issue(db)
    db.clock.now += 3600
    assert db.access(t.access_token) is None and db.refresh("app", t.refresh_token)
    db.clock.now += 30 * 86400 - 3600
    assert db.refresh("app", t.refresh_token) is None
    db.cleanup()
    with closing(sqlite3.connect(db.path)) as conn:
        assert not conn.execute("SELECT * FROM credentials").fetchall()
        assert not conn.execute("SELECT * FROM clients").fetchall()


def test_scope_and_request_binding(db):
    for change in (
        {"resource": RESOURCE + "2"},
        {"scopes": ["read", "admin"]},
        {"redirect_uri": RESOURCE},
    ):
        with pytest.raises(ValueError):
            db.pending("app", AuthorizationParams(**{**params().model_dump(), **change}))
    rid = db.pending("app", params(["read", "offline_access"]))
    replaced, pair = db.pair(), db.pair()
    with pytest.raises(ValueError):
        db.approve(rid, replaced, ["read"])
    with pytest.raises(ValueError):
        db.approve(rid, pair, SCOPES)
    code = db.approve(rid, pair, ["read"])
    assert not db.request(rid)
    t = db.exchange("app", code.code)
    assert db.access(t.access_token).scopes == ["read"] and t.refresh_token is None


def test_wrong_client_or_resource_cannot_redeem_or_revoke(db):
    other = Store(db.path, RESOURCE + "2", db.clock)
    db.register(client("other"))
    code = grant(db).code
    for store, cid in ((db, "other"), (other, "app")):
        assert not store.code(cid, code)
        with pytest.raises(ValueError):
            store.exchange(cid, code)
    t = db.exchange("app", code)
    assert not other.access(t.access_token)
    assert not db.access(t.refresh_token) and not db.refresh("app", t.access_token)
    for store, cid in ((db, "other"), (other, "app")):
        store.revoke(t.access_token, cid)
        assert not store.refresh(cid, t.refresh_token)
        with pytest.raises(ValueError):
            store.rotate(cid, t.refresh_token, SCOPES)
    assert db.access(t.access_token) and db.refresh("app", t.refresh_token)


@pytest.mark.parametrize("replay", ["rotate", "refresh"])
def test_refresh_rotation_and_replay_revokes_only_its_family(db, replay):
    other, original = issue(db), issue(db)
    reduced = ["read", "offline_access"]
    current = db.rotate("app", original.refresh_token, reduced)
    assert not db.access(original.access_token)
    assert db.refresh("app", current.refresh_token).scopes == reduced
    with pytest.raises(ValueError):
        db.rotate("app", current.refresh_token, SCOPES)
    assert db.access(current.access_token)
    assert not db.refresh("wrong", original.refresh_token)
    assert db.access(current.access_token)
    if replay == "rotate":
        with pytest.raises(ValueError):
            db.rotate("app", original.refresh_token, reduced)
    else:
        assert not db.refresh("app", original.refresh_token)
    assert not db.access(current.access_token) and not db.refresh("app", current.refresh_token)
    assert db.access(other.access_token) and db.refresh("app", other.refresh_token)


def test_revoke_and_revoke_all(db):
    one, two = issue(db), issue(db)
    db.revoke(one.access_token, "app")
    assert not db.refresh("app", one.refresh_token)
    assert db.access(two.access_token)
    code = grant(db).code
    rid, pair = db.pending("app", params()), db.pair()
    db.revoke_all()
    assert db.client("app")
    assert not db.access(two.access_token) and not db.refresh("app", two.refresh_token)
    assert not db.code("app", code) and not db.request(rid)
    with pytest.raises(ValueError):
        db.approve(db.pending("app", params()), pair, SCOPES)


def test_atomic_pair_code_and_refresh(db):
    def race(f):
        def run(_):
            try:
                return f()
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            result = [x for x in pool.map(run, range(4)) if x is not None]
        assert len(result) == 1
        return result[0]

    pair = db.pair()
    code = race(lambda: db.approve(db.pending("app", params()), pair, SCOPES))
    tokens = race(lambda: db.exchange("app", code.code))
    replacement = race(lambda: db.rotate("app", tokens.refresh_token, SCOPES))
    assert not db.access(replacement.access_token)


def test_capacity_and_rollback(db, monkeypatch):
    monkeypatch.setattr(oauth_store, "MAX_CLIENTS", 1)
    with pytest.raises(ValueError):
        db.register(client("other"))
    monkeypatch.setitem(oauth_store.LIMITS, "request", 1)
    db.pending("app", params())
    with pytest.raises(ValueError):
        db.pending("app", params())
    db.clock.now += 300
    code = grant(db).code
    monkeypatch.setitem(oauth_store.LIMITS, "refresh", 0)
    with pytest.raises(ValueError):
        db.exchange("app", code)
    assert db.code("app", code)


def test_capacity_reclaims_abandoned_registrations_only(db, monkeypatch):
    monkeypatch.setattr(oauth_store, "MAX_CLIENTS", 2)
    db.register(client("abandoned"))
    t = issue(db)
    db.clock.now += 1800
    db.register(client("new"))
    assert db.client("new") and not db.client("abandoned")
    assert db.client("app") and db.access(t.access_token)
    rotated = db.rotate("app", t.refresh_token, SCOPES)
    db.clock.now += 30 * 86400 - 1800
    db.cleanup()
    assert db.client("app") and db.refresh("app", rotated.refresh_token)
