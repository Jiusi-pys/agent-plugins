"""Owner-only decision inspection. All data is synthetic."""

import sqlite3
from types import SimpleNamespace

import pytest
import test_social_actions as fixtures
from starlette.testclient import TestClient

from beeper_personal import social_web as web

ctx = fixtures.ctx
HOST = "100.77.88.99"
URL = f"http://{HOST}:8766"


@pytest.fixture
def audit(ctx, monkeypatch):
    import beeper_personal

    calls = []

    def inspect(db, *, mode, msg_pk):
        # The API must open the SQLite archive in read-only mode, including during replay.
        with pytest.raises(sqlite3.OperationalError):
            db.execute("UPDATE people SET alias='changed'")
        calls.append((mode, msg_pk))
        return {
            "mode": mode or "replay",
            "records": [],
            "detail": {"context": [{"text": "private audit only"}]},
        }

    monkeypatch.setattr(beeper_personal, "social_audit", SimpleNamespace(inspect=inspect), raising=False)
    monkeypatch.setattr(web, "allowed", lambda *_: True)
    with TestClient(web.create_app(ctx.data, HOST), base_url=URL) as client:
        yield client, calls
    assert not ctx.posts and not ctx.q.jobs()


def test_audit_owner_scope_no_cache_or_operations(audit, monkeypatch):
    client, calls = audit
    monkeypatch.setattr(web, "allowed", lambda *_: False)
    for url in ("/audit", "/api/audit"):
        assert client.get(url, headers={"x-forwarded-for": HOST}).status_code == 403
    monkeypatch.setattr(web, "allowed", lambda *_: True)
    for headers in (
        {"Host": "wrong.invalid"},
        {"Origin": "https://wrong.invalid"},
        {"Sec-Fetch-Site": "cross-site"},
    ):
        assert client.get("/api/audit", headers=headers).status_code == 403
    assert client.post("/api/audit", json={"approve": True}).status_code == 404
    assert not calls
    page = client.get("/audit")
    assert page.status_code == 200 and "决策审计" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "__NONCE__" not in page.text and "private audit only" not in page.text
    assert "private audit only" not in client.get("/api/view").text
    assert not calls


def test_audit_forwards_only_selected_scope(audit):
    client, calls = audit
    for suffix in ("", "?mode=live", "?mode=replay&msg_pk=23", "?mode=live&msg_pk=42"):
        r = client.get("/api/audit" + suffix)
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"
        assert "csrf" not in r.json()
        assert r.json()["detail"]["context"][0]["text"] == "private audit only"
    assert calls == [(None, None), ("live", None), ("replay", 23), ("live", 42)]


@pytest.mark.parametrize(
    "query",
    [
        "mode=all",
        "mode=live&mode=replay",
        "msg_pk=0",
        "mode=live&msg_pk=0",
        "mode=live&msg_pk=9223372036854775808",
        "mode=replay&msg_pk=-1",
        "mode=live&msg_pk=1&msg_pk=2",
        "mode=live&msg_pk=1.0",
        "mode=live&msg_pk=１２",
        "mode=live&token=unknown",
    ],
)
def test_bad_audit_request_stops_before_reading(audit, query):
    client, calls = audit
    assert client.get("/api/audit?" + query).status_code == 400
    assert not calls
