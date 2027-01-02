"""Synthetic sender identities and a fake clock only. No Mac, gateway or live account."""

from concurrent.futures import ThreadPoolExecutor

import pytest
import test_social_actions as fixtures
from starlette.testclient import TestClient

from beeper_personal import social_grants as grants
from beeper_personal import social_web as web
from beeper_personal.followup_rules import intake_mode

ctx = fixtures.ctx
SCOPE = {"person_id": "p", "account_id": "wx", "chat_id": "c"}
HOST = "100.77.88.99"
URL = f"http://{HOST}:8766"
DAY = 86_400_000


@pytest.fixture
def demo(ctx):
    with ctx.db:
        grants.ensure(ctx.db)
        ctx.db.execute("INSERT INTO person_tags VALUES ('p','classmate',0)")
    ctx.payload = {**SCOPE, "expires_ms": ctx.now + DAY, "capabilities": list(grants.CAPABILITIES)}
    return ctx


def issue(ctx, **options):
    with ctx.db:
        preview = grants.preview(ctx.db, {**ctx.payload, **options}, ctx.now)
        return grants.approve(ctx.db, preview["token"], ctx.now)


def resolved(ctx, capability="reply.create", trigger=0, delay=0, **scope):
    return grants.resolve(
        ctx.db,
        **{**SCOPE, **scope},
        trigger_ms=ctx.now + trigger,
        now_ms=ctx.now + delay,
        capability=capability,
    )


def test_no_commit_from_ensure(ctx):
    ctx.db.execute("BEGIN IMMEDIATE")
    grants.ensure(ctx.db)
    grants.ensure(ctx.db)
    assert ctx.db.in_transaction
    ctx.db.rollback()


def test_bound_grant_independent_from_relationship(demo):
    ctx = demo
    assert not resolved(ctx)
    rule = issue(ctx, capabilities=["reply.create", "reply.create"])
    assert rule["capabilities"] == ["reply.create"]
    assert rule["sender_id"] == "friend" and rule["bound_ms"] == 0
    assert rule["version"] == 1 and not rule["automatic_writes"]
    assert rule["execution"] == "simulation"
    assert resolved(ctx)["id"] == rule["id"] and resolved(ctx)["wait_minutes"] == 5
    assert not resolved(ctx, "game.create") and not resolved(ctx, "reply.complete")
    assert not resolved(ctx, "send") and not resolved(ctx, "auto_reply")
    assert not resolved(ctx, trigger=-1) and not resolved(ctx, trigger=1)
    assert not resolved(ctx, delay=DAY)
    for key in SCOPE:
        assert not resolved(ctx, **{key: "other"})
    assert intake_mode(ctx.db, "p") == "notify_only"
    assert not ctx.posts and not ctx.q.jobs()
    assert grants.overview(ctx.db, ctx.now + DAY)["grants"][0]["state"] == "expired"


def test_quiet_hours_at_source_and_dispatch(demo):
    # START is 13:20 Shanghai time. 23:00 and 08:00 are the quiet interval boundaries.
    ctx = demo
    issue(ctx)
    night = (9 * 60 + 40) * 60000
    morning = night + 9 * 3600000
    assert resolved(ctx, delay=night - 1)
    assert not resolved(ctx, delay=night)
    assert not resolved(ctx, trigger=night, delay=morning)
    assert resolved(ctx, "reply.complete", trigger=night, delay=night)
    assert resolved(ctx, trigger=morning, delay=morning)
    issue(ctx, allow_night=True)
    assert resolved(ctx, trigger=night, delay=night)


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE identities SET enabled_since_ms=10",
        "UPDATE people SET muted=1",
        "INSERT INTO person_tags VALUES('p','silent',0)",
        "INSERT INTO person_tags VALUES('p','merchant',0)",
        "UPDATE person_tags SET tag_id='stranger'",
        "UPDATE chats SET active=0",
        "UPDATE chats SET kind='group'",
        "UPDATE accounts SET network='Other'",
        "UPDATE messages SET deleted=1",
        "UPDATE messages SET is_sender=1",
    ],
)
def test_revalidate_approval_and_delivery(demo, mutation):
    ctx = demo
    issue(ctx, allow_night=True)
    draft = grants.preview(ctx.db, ctx.payload, ctx.now)
    ctx.db.execute(mutation)
    with pytest.raises(ValueError):
        grants.approve(ctx.db, draft["token"], ctx.now)
    assert all(not resolved(ctx, c) for c in grants.CAPABILITIES)
    assert grants.overview(ctx.db, ctx.now)["grants"][0]["state"] == "blocked"


def test_unambiguous_sender_and_binding(demo):
    ctx = demo
    issue(ctx)
    ctx.incoming("another", sender="other")
    assert not resolved(ctx)
    assert not grants.overview(ctx.db, ctx.now)["targets"]
    with pytest.raises(ValueError):
        grants.preview(ctx.db, ctx.payload, ctx.now)


@pytest.mark.parametrize(
    "fields",
    [
        {"capabilities": []},
        {"capabilities": "game.create"},
        {"capabilities": ["send"]},
        {"wait_minutes": True},
        {"wait_minutes": 0},
        {"daily_cap": 0},
        {"daily_cap": False},
        {"allow_night": "true"},
        {"sender_id": "fake"},
        {"automatic_writes": True},
        {"approve": True},
        {"expires_ms": 0},
        {"account_id": "other"},
        {"person_id": None},
    ],
)
def test_reject_unapproved_scopes_and_types(demo, fields):
    with pytest.raises(ValueError):
        grants.preview(demo.db, {**demo.payload, **fields}, demo.now)


def test_stale_replay_and_revocation(demo):
    ctx = demo
    draft = grants.preview(ctx.db, ctx.payload, ctx.now)
    assert not resolved(ctx)
    with pytest.raises(ValueError):
        grants.approve(ctx.db, draft["token"], ctx.now + grants.PREVIEW_MS)
    first = issue(ctx)
    with pytest.raises(ValueError):
        grants.approve(ctx.db, draft["token"], ctx.now)
    ctx.now += 1
    second = issue(ctx, daily_cap=3, wait_minutes=7)
    assert second["replaces_id"] == first["id"] and second["version"] == 2
    assert not resolved(ctx, trigger=-1)
    assert resolved(ctx)["daily_cap"] == 3 and resolved(ctx)["wait_minutes"] == 7
    pending = grants.preview(ctx.db, ctx.payload, ctx.now)
    with pytest.raises(ValueError):
        grants.revoke(ctx.db, first["id"], ctx.now)
    grants.revoke(ctx.db, second["id"], ctx.now)
    with pytest.raises(ValueError):
        grants.approve(ctx.db, pending["token"], ctx.now)
    assert not resolved(ctx)
    entries = grants.overview(ctx.db, ctx.now)["grants"]
    assert [r["state"] for r in entries] == ["revoked", "replaced"]
    assert "private history" not in str(entries)


def test_private_api(demo, monkeypatch):
    ctx = demo
    monkeypatch.setattr(web, "milliseconds", lambda: ctx.now)
    monkeypatch.setattr(web, "allowed", lambda *_: False)
    with TestClient(web.create_app(ctx.data, HOST), base_url=URL) as client:
        assert client.get("/api/lifecycle").status_code == 403
        monkeypatch.setattr(web, "allowed", lambda *_: True)
        assert client.get("/lifecycle").status_code == 200
        assert client.get("/api/grant-approve").status_code == 404
        result = client.get("/api/lifecycle").json()
        assert len(result["targets"]) == 1 and not result["grants"]
        assert result["automatic_writes"] is False and "private history" not in str(result)
        csrf = result["csrf"]
        client.headers.update({"Origin": URL})
        assert client.post("/api/grant-preview", json=ctx.payload).status_code == 403
        client.headers.update({"X-Social-CSRF": csrf})
        assert (
            client.post(
                "/api/grant-preview", json=ctx.payload, headers={"Origin": "https://invalid.test"}
            ).status_code
            == 403
        )
        draft = client.post("/api/grant-preview", json=ctx.payload).json()
        assert not resolved(ctx)
        token = {"token": draft["token"]}
        for fields in (
            {},
            {"approve": 1},
            {"approve": True, "wait_minutes": 1},
            {"approve": True, "token": "?"},
        ):
            assert client.post("/api/grant-approve", json={**token, **fields}).status_code == 400

        def submit(_):
            return client.post("/api/grant-approve", json={**token, "approve": True}).status_code

        with ThreadPoolExecutor(max_workers=3) as pool:
            assert sorted(pool.map(submit, range(3))) == [200, 400, 400]
        gid = resolved(ctx)["id"]
        summary = client.get("/api/lifecycle").json()
        assert summary["grants"][0]["id"] == gid and draft["token"] not in str(summary)
        assert summary["grants"][0]["approved_by"] == "owner"
        assert client.post("/api/grant-revoke", json={"id": gid}).status_code == 400
        assert client.post("/api/grant-revoke", json={"id": gid, "revoke": True}).status_code == 200
        assert not resolved(ctx) and not ctx.posts and not ctx.q.jobs()
