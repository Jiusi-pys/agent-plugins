"""Synthetic message repairs, analysis leases and delayed owner reports."""

from unittest.mock import Mock

import pytest
import test_social_lifecycle as fixtures

from beeper_personal import social_audit as audit
from beeper_personal import social_context as context
from beeper_personal import social_lifecycle as life
from beeper_personal import social_plan as planner
from beeper_personal import social_triage as triage

pytest_plugins = ("test_wechat_listener",)
demo = fixtures.demo


def pk(db, mid):
    return db.execute("SELECT msg_pk FROM messages WHERE id=?", (mid,)).fetchone()[0]


def test_migration_replaces_old_trigger_and_withdraws_type_only_changes(demo):
    d = demo
    d.authorize()
    d.send("a", "现在方便吗？", 0)
    d.check(0)
    key = pk(d.db, "a")
    with d.db:
        d.db.execute("DROP TRIGGER social_remove_evidence")
        d.db.execute("""CREATE TRIGGER social_remove_evidence AFTER UPDATE OF text ON messages
            BEGIN UPDATE social_inputs SET valid=0 WHERE msg_pk=NEW.msg_pk; END""")
    triage.enable(d.db, d.clock())
    with d.db:
        d.db.execute("UPDATE messages SET kind='NOTICE' WHERE msg_pk=?", (key,))
    row = life._input(d.db, key)
    assert (row["state"], row["valid"], row["dirty"]) == ("withdrawn", 0, 1)
    d.check(301)
    assert not d.effects()


@pytest.mark.parametrize("during_inference", [False, True])
def test_ineligible_trigger_cannot_block_following_messages(demo, during_inference):
    d = demo
    d.send("a", "现在方便吗？", 0)
    d.send("b", "稍后联系", 1)
    first, second = pk(d.db, "a"), pk(d.db, "b")

    def invalidate():
        # Emulate a queued row repaired under the older, type-blind trigger.
        with d.db:
            d.db.execute("DROP TRIGGER social_remove_evidence")
            d.db.execute("UPDATE messages SET kind='NOTICE' WHERE msg_pk=?", (first,))

    def extract(payload):
        if payload["msg_pk"] == first:
            assert during_inference
            invalidate()
        return context.fallback(payload)

    if not during_inference:
        invalidate()
    d.check(1, extract=extract)
    row = life._input(d.db, first)
    assert (row["state"], row["valid"], row["lease"]) == ("ignored", 0, 0)
    assert not audit._load(d.db, first, "live")
    assert life._input(d.db, second)["state"] == "done"
    assert [m["msg_pk"] for m in audit._load(d.db, second, "live")["context"]] == [second]


@pytest.mark.parametrize("change", ["unchanged", "withdrawn", "edited", "rebound", "reason", "replay"])
def test_delayed_report_requires_original_live_evidence(demo, monkeypatch, change):
    d = demo
    d.send("a", "答辩的地点有变动", 0)
    d.check(0)
    d.send("b", "明天答辩改到南楼，记得带证件", 1)
    first, second = pk(d.db, "a"), pk(d.db, "b")
    proposal = {
        "topic": "答辩变更",
        "summary": "留意地点调整，核对所需材料。",
        "intent": "observe",
        "routes": [],
        "report": "notice",
        "evidence": [first, second],
    }
    monkeypatch.setattr(context, "extract", context.fallback)
    monkeypatch.setattr(planner, "propose", lambda *_: proposal)
    assert life.analyze_one(d.db, clock=d.clock)
    with d.db:
        message = d.db.execute("SELECT * FROM messages WHERE msg_pk=?", (second,)).fetchone()
        assert triage.defer(d.db, message, d.clock())
    assert triage.decide_one(d.db, clock=d.clock)
    assert d.db.execute("SELECT notice FROM social_triage").fetchone()[0] == "pending"
    unavailable = Mock(return_value={"ok": False, "status": "unavailable"})
    assert triage.deliver_one(d.db, clock=d.clock, send=unavailable)
    unavailable.assert_called_once()
    with d.db:
        if change == "withdrawn":
            d.db.execute("UPDATE messages SET deleted=1 WHERE msg_pk=?", (first,))
        elif change == "edited":
            d.db.execute("UPDATE messages SET text='重新确认' WHERE msg_pk=?", (first,))
        elif change == "rebound":
            d.db.execute("UPDATE identities SET enabled_since_ms=enabled_since_ms+1")
        elif change == "reason":
            d.db.execute("UPDATE social_triage SET reason='urgent'")
        elif change == "replay":
            d.db.execute("UPDATE social_audits SET mode='replay' WHERE msg_pk=?", (second,))
    d.now[0] += 35
    sender = Mock(return_value={"ok": True, "status": "sent"})
    assert triage.deliver_one(d.db, clock=d.clock, send=sender)
    state = d.db.execute("SELECT notice FROM social_triage").fetchone()[0]
    if change == "unchanged":
        sender.assert_called_once()
        assert state == "sent"
    else:
        sender.assert_not_called()
        assert state == "suppressed"


def test_rebound_contact_hides_audit_preview_and_recommendation(demo):
    d = demo
    d.send("original", "周日来取相机吗？", 0)
    d.check(0)
    assert audit.inspect(d.db, "live")["records"][0]["preview"]
    with d.db:
        d.db.execute("UPDATE identities SET enabled_since_ms=enabled_since_ms+1")
    records = audit.inspect(d.db, "live")
    assert not records["records"][0]["preview"]
    assert records["records"][0]["intent"] is None
    assert records["detail"]["context"][0]["redacted"]
    assert "周日来取相机" not in str(records)
    assert not audit.summaries(d.db, None)
