"""Only synthetic conversations, mock effect states and a temporary archive."""

import pytest
import test_social_lifecycle as fixtures

from beeper_personal import social_apple
from beeper_personal import social_audit as audit
from beeper_personal import social_context as context
from beeper_personal import social_grants as grants
from beeper_personal import social_lifecycle as life
from beeper_personal import social_replay as replay
from beeper_personal.followup_store import connect

pytest_plugins = ("test_wechat_listener",)
demo = fixtures.demo
BINDING = "ad" * 16
RID = "ce" * 14


def confirm(d, cap, state, receipt=None):
    with d.db:
        social_apple.ensure(d.db)
        d.db.execute("UPDATE social_effects SET state=? WHERE capability=?", (state, cap))
        d.db.execute(
            """INSERT OR REPLACE INTO social_apple_jobs(effect_id,request_id,receipt,receipt_ms)
            SELECT id,?||printf('%04x',id),?,? FROM social_effects WHERE capability=?""",
            (RID, receipt or state, d.clock(), cap),
        )


def issue(d, *, approve=True):
    payload = {
        "execution": "apple",
        "person_id": d.person,
        "account_id": "a",
        "chat_id": "chat",
        "capabilities": list(grants.CAPABILITIES),
        "expires_ms": d.clock() + 86_400_000,
    }
    with d.db:
        preview = grants.preview(d.db, payload, d.clock(), binding=BINDING)
        if approve:
            return grants.approve(d.db, preview["token"], d.clock(), binding=BINDING)["id"]


def hooks(d, *, mode="live", pk=None):
    page = audit.inspect(d.db, mode, pk)
    assert BINDING not in str(page) and RID not in str(page)
    rows = page["detail"]["actions"]
    assert all(row["reason"] for row in rows)
    return {row["hook"]: row for row in rows}


@pytest.fixture
def pending(demo, monkeypatch):
    d = demo
    monkeypatch.setattr(audit, "milliseconds", d.clock)
    d.gid = issue(d)
    d.send("first", "今晚八点玩游戏吗？", 1)
    assert life.analyze_one(d.db, clock=d.clock, extract=context.fallback)
    d.pk = d.db.execute("SELECT msg_pk FROM social_inputs").fetchone()[0]
    first = life._input(d.db, d.pk)
    # Project the same window and effect rows as the worker. Do not run any
    # dispatch loop or connect to EventKit during these receipt tests.
    with d.db:
        life._windows(d.db, life._scope(first), d.clock())
        d.window = d.db.execute("SELECT id FROM social_windows").fetchone()[0]
        life._effect(
            d.db, first, "reply.create", d.gid, d.clock(), window=d.window, due=d.clock() + 360_000
        )
        d.eid = d.db.execute("SELECT id FROM social_effects").fetchone()[0]
    return d


@pytest.mark.parametrize(
    ("state", "status"),
    [
        ("waiting", "pending"),
        ("apple_pending", "pending"),
        ("apple_sent", "pending"),
        ("created", "executed"),
        ("completed", "review"),  # wrong operation
        ("unknown", "review"),
        ("review", "review"),
        ("failed", "blocked"),
        ("blocked", "blocked"),
        ("quota", "blocked"),
        ("expired", "blocked"),
    ],
)
def test_only_matching_mac_confirmation_is_successful(pending, state, status):
    d = pending
    confirm(d, "reply.create", state)
    page = audit.inspect(d.db, "live")
    assert page["automatic_writes"] and page["detail"]["policy"]["automatic_writes"]
    paths = hooks(d)
    assert paths["reply.create"]["status"] == paths["eventkit.create"]["status"] == status
    assert paths["eventkit.create"]["capability"] == "reply.create"
    assert ("已核验" in paths["eventkit.create"]["reason"]) == (state == "created")
    projection = audit.summaries(d.db, d.person)
    assert projection[0]["actions"] == page["detail"]["actions"]
    assert BINDING not in str(projection) and RID not in str(projection)
    assert BINDING not in audit._encode(audit._load(d.db, d.pk, "live"))


def test_separate_completion_and_activity_receipts_and_revoke(pending):
    d = pending
    confirm(d, "reply.create", "created")
    d.send("response", "好，八点见！", 360, owner=True)
    reply = d.db.execute("SELECT * FROM social_inputs WHERE direction='owner'").fetchone()
    with d.db:
        life._windows(d.db, life._scope(reply), d.clock())
        life._effect(d.db, reply, "reply.complete", d.gid, d.clock(), window=d.window, original=d.eid)
    assert life.analyze_one(d.db, clock=d.clock, extract=context.fallback)
    confirm(d, "reply.complete", "apple_sent", "dispatched")
    confirm(d, "game.create", "created")
    current = hooks(d)
    assert current["eventkit.complete"]["status"] == current["reply.complete"]["status"] == "pending"
    assert current["eventkit.create"]["status"] == current["game.create"]["status"] == "executed"
    confirm(d, "reply.complete", "completed")
    with d.db:
        grants.revoke(d.db, d.gid, d.clock())
    assert not audit.inspect(d.db, "live")["automatic_writes"]
    assert hooks(d)["eventkit.complete"]["status"] == "executed"
    assert hooks(d, pk=d.pk)["eventkit.create"]["status"] == "executed"
    d.send("after", "又有变化吗？", 362)
    assert life.analyze_one(d.db, clock=d.clock, extract=context.fallback)
    assert hooks(d)["eventkit.create"]["status"] == "blocked"


def test_apple_replay_cannot_inherit_live_permissions_or_receipts(pending):
    d = pending
    confirm(d, "reply.create", "created")
    with connect(d.path) as source:
        rows = replay.run(source, [], [d.pk], extract=context.fallback)
    replay.publish(d.db, rows)
    page = audit.inspect(d.db, "replay")
    assert not page["automatic_writes"] and not page["detail"]["policy"]["automatic_writes"]
    assert not page["detail"]["policy"]["grants"]
    assert not page["detail"]["policy"]["apple_capabilities"]
    assert hooks(d, mode="replay")["eventkit.create"]["status"] == "blocked"
    assert hooks(d)["eventkit.create"]["status"] == "executed"
    assert d.effects() == [("reply.create", "created")]


def test_missing_inconsistent_or_late_receipt_needs_review(pending):
    d = pending
    with d.db:
        d.db.execute("UPDATE social_effects SET state='created'")
    assert hooks(d)["eventkit.create"]["status"] == "review"
    confirm(d, "reply.create", "created", "dispatched")
    assert hooks(d)["eventkit.create"]["status"] == "review"
    confirm(d, "reply.create", "review", "created")
    display = hooks(d)["eventkit.create"]
    assert display["status"] == "review" and "曾确认" in display["reason"]


def test_preview_alone_and_simulation_never_approve_apple(demo):
    d = demo
    issue(d, approve=False)
    d.send("preview", "你好", 1)
    d.check(1)
    assert hooks(d)["eventkit.create"]["status"] == "blocked"
    d.authorize()
    d.send("simulation", "在吗？", 2)
    d.check(302)
    entries = hooks(d)
    assert entries["reply.create"]["status"] == "simulated"
    assert entries["eventkit.create"]["status"] == "blocked"
    # A malformed receipt on a simulation-only effect cannot create real authority.
    with d.db:
        d.db.execute("UPDATE social_effects SET state='created'")
    assert hooks(d)["eventkit.create"]["status"] == "blocked"


@pytest.mark.parametrize(
    ("result", "status"), [("blocked", "skipped"), ("unknown", "review"), ("created", "blocked")]
)
def test_reply_before_creation_receipt(pending, result, status):
    d = pending
    confirm(d, "reply.create", "apple_sent", "dispatched")
    d.send("reply", "知道了", 310, owner=True)
    reply = d.db.execute("SELECT * FROM social_inputs WHERE direction='owner'").fetchone()
    with d.db:
        life._windows(d.db, life._scope(reply), d.clock())
    assert life.analyze_one(d.db, clock=d.clock, extract=context.fallback)
    path = hooks(d)["eventkit.complete"]
    assert path["status"] == "pending" and "原提醒" in path["reason"]
    if result == "created":
        with d.db:
            grants.revoke(d.db, d.gid, d.clock())
    confirm(d, "reply.create", result)
    assert hooks(d)["eventkit.complete"]["status"] == status
    assert d.effects() == [("reply.create", result)]
