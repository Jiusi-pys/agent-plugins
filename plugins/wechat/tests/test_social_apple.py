"""End-to-end scoped EventKit jobs. Only a synthetic archive and a local fake Mac."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
import test_social_lifecycle as fixtures

from beeper_personal import apple_actions as apple
from beeper_personal import social_apple as bridge
from beeper_personal import social_audit as audit
from beeper_personal import social_context as context
from beeper_personal import social_grants as grants
from beeper_personal import social_lifecycle as life
from beeper_personal import social_plan as plan

pytest_plugins = ("test_wechat_listener",)
demo = fixtures.demo
PIN = "43" * 16


@pytest.fixture
def auto(demo, monkeypatch):
    d = demo
    d.data = d.path.parent
    for module in (life, audit):
        monkeypatch.setattr(module, "milliseconds", d.clock)
    monkeypatch.setattr(apple, "_now", d.clock)
    monkeypatch.setattr(context, "extract", context.fallback)
    monkeypatch.setattr(
        plan,
        "propose",
        lambda payload, facts: {
            "topic": "活动核对",
            "summary": "参考当轮交流，保留本地状态。",
            "intent": "activity" if any(f["phase"] == "accepted" for f in facts) else "observe",
            "report": "none",
            "routes": [],
            "evidence": [payload["msg_pk"]],
        },
    )

    def issue(**extras):
        rule = {
            "execution": "apple",
            "person_id": d.person,
            "account_id": "a",
            "chat_id": "chat",
            "capabilities": list(grants.CAPABILITIES),
            "expires_ms": d.clock() + 86_400_000,
        }
        with d.db:
            draft = grants.preview(d.db, {**rule, **extras}, d.clock(), binding=PIN)
            return grants.approve(d.db, draft["token"], d.clock(), binding=PIN)["id"]

    def poll(binding=PIN):
        with d.db:
            d.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('social_context_heartbeat',?)", (str(d.clock()),)
            )
        return apple.open_poll(
            d.data,
            {
                "bridge_version": apple.VERSION,
                "checked_at": datetime.fromtimestamp(d.clock() / 1000, UTC).isoformat(),
                "authorization": "full",
                "accessible_lists": 2,
                "writable_lists": 2,
                "icloud_lists": 2,
                "social_writable": True,
                "binding": binding,
                "write_enabled": True,
            },
        )

    def step(sec):
        d.check(sec, extract=None)
        for _ in range(8):
            if not life.analyze_one(d.db, clock=d.clock):
                break
        life.reconcile(d.db, d.clock())
        return life.overview(d.db, d.person)

    d.issue = issue
    d.poll = poll
    d.step = step
    d.gid = issue()
    d.send("one", "今晚八点玩游戏吗？", 0)
    d.step(0)
    d.send("two", "在吗", 60)
    assert not d.step(299)["effects"]
    overview = d.step(300)
    assert overview["automatic_writes"] and overview["rules"][0]["execution"] == "apple"
    assert PIN not in str(overview)
    assert d.effects() == [("reply.create", "apple_pending")]
    return d


@pytest.mark.parametrize("late", [False, True])
def test_one_alarm_then_exact_checkmark_and_distinct_confirmed_game(auto, late):
    d = auto
    slot = d.poll()
    with ThreadPoolExecutor(max_workers=3) as pool:
        items = list(pool.map(lambda _: bridge.claim(d.data, slot), range(3)))
    (first,) = [x for x in items if x]
    assert first["op"] == "create" and first["binding"] == PIN and first["title"].startswith("回复")
    assert first["due_ms"] == d.clock() + 60000
    assert d.effects() == [("reply.create", "apple_sent")]
    assert not bridge.claim(d.data, d.poll())
    if not late:
        assert apple.receipt(d.data, first["delivery"], "created")
        d.step(302)
    d.send("response", "好，今晚八点一起玩游戏！", 306, owner=True)
    d.step(306)
    if late:
        assert not any(c == "reply.complete" for c, _ in d.effects())
        assert apple.receipt(d.data, first["delivery"], "created")
        d.step(307)
    assert apple.receipt(d.data, first["delivery"], "created")
    close = bridge.claim(d.data, d.poll())
    assert close["op"] == "complete" and close["origin_id"] == first["request_id"]
    assert not close["title"] and close["due_ms"] == first["due_ms"]
    assert apple.receipt(d.data, close["delivery"], "completed")
    d.step(308)
    game = bridge.claim(d.data, d.poll())
    assert (
        game["op"] == "create" and game["title"].endswith("玩游戏") and game["due_ms"] == fixtures.EIGHT
    )
    assert apple.receipt(d.data, game["delivery"], "created")
    overview = d.step(309)
    assert sorted(d.effects()) == [
        ("game.create", "created"),
        ("reply.complete", "completed"),
        ("reply.create", "created"),
    ]
    assert all(e["receipt"] == e["state"] and e["execution"] == "apple" for e in overview["effects"])
    assert overview["effects"][-1]["completed_ms"]
    assert not bridge.claim(d.data, d.poll())
    hooks = {a["hook"]: a["status"] for a in audit.inspect(d.db, "live")["detail"]["actions"]}
    assert hooks["eventkit.complete"] == "executed" and hooks["eventkit.create"] == "executed"


@pytest.mark.parametrize(
    "reason",
    [
        "reply",
        "revoke",
        "replace",
        "mute",
        "withdraw",
        "rename",
        "poll",
        "timeout",
        "heartbeat",
        "network",
        "quiet",
        "no_approval",
    ],
)
def test_recheck_at_claim(auto, reason):
    d = auto
    if reason == "reply":
        d.send("answer", "已收到", 301, owner=True)
    if reason == "replace":
        d.issue()
    slot = d.poll("a" * 32 if reason == "rename" else PIN)
    with d.db:
        if reason == "revoke":
            grants.revoke(d.db, d.gid, d.clock())
        elif reason == "mute":
            d.db.execute("UPDATE people SET muted=1")
        elif reason == "withdraw":
            d.db.execute("UPDATE messages SET deleted=1 WHERE id='one'")
        elif reason == "poll":
            d.db.execute("UPDATE social_polls SET checked_ms=checked_ms-10000")
        elif reason == "timeout":
            d.db.execute("UPDATE social_effects SET created_ms=created_ms-1000000")
        elif reason == "heartbeat":
            d.db.execute("DELETE FROM meta WHERE key='social_context_heartbeat'")
        elif reason == "network":
            d.db.execute("UPDATE meta SET value='offline' WHERE key='ws'")
        elif reason == "quiet":
            d.db.execute("UPDATE social_effects SET charged_day='2000-01-01'")
        elif reason == "no_approval":
            d.db.execute("DELETE FROM social_apple_grants")
    assert not bridge.claim(d.data, slot)
    d.step(302)
    with apple._db(d.data) as state:
        assert not state.execute("SELECT 1 FROM requests").fetchone()
    if reason == "reply":
        assert not bridge.claim(d.data, d.poll())


def test_uncertain_handoff_does_not_repeat_and_late_receipt_reconciles(auto):
    d = auto
    item = bridge.claim(d.data, d.poll())
    with d.db:
        d.db.execute("UPDATE social_effects SET state='apple_pending'")
        d.db.execute("UPDATE social_apple_jobs SET receipt=NULL")
    assert not bridge.claim(d.data, d.poll())
    d.step(331)
    assert d.effects() == [("reply.create", "unknown")]
    assert not bridge.claim(d.data, d.poll())
    assert apple.receipt(d.data, item["delivery"], "created")
    d.step(340)
    assert d.effects() == [("reply.create", "created")]
    assert not bridge.claim(d.data, d.poll())


def test_failed_creation_never_checked_off(auto):
    item = bridge.claim(auto.data, auto.poll())
    assert apple.receipt(auto.data, item["delivery"], "failed")
    auto.send("response", "不玩了", 301, owner=True)
    auto.step(302)
    assert auto.effects() == [("reply.create", "failed")]
    assert not bridge.claim(auto.data, auto.poll())


def test_manual_poll_has_priority(auto):
    slot = auto.poll()
    request = apple.create_reminder(
        auto.data, request_id="6" * 32, title="手动", due_ms=auto.clock() + 60000, binding=PIN
    )
    assert request["status"] == "pending"
    assert not bridge.claim(auto.data, slot)
    assert apple.claim(auto.data, slot)["title"] == "手动"
    assert bridge.claim(auto.data, auto.poll())["title"] != "手动"


def test_unclaimed_does_not_charge_and_new_version_cannot_reset_quota(auto):
    d = auto
    with d.db:
        d.db.execute("UPDATE social_grants SET daily_cap=1")
    d.send("before", "明白", 301, owner=True)
    d.step(302)
    assert not bridge.claim(d.data, d.poll())
    assert not d.db.execute("SELECT charged_day FROM social_effects").fetchone()[0]
    d.send("new", "今天还来吗？", 305)
    d.step(605)
    first = bridge.claim(d.data, d.poll())
    assert apple.receipt(d.data, first["delivery"], "created")
    d.send("answer", "去", 607, owner=True)
    d.step(608)
    assert not bridge.claim(d.data, d.poll())
    d.issue(daily_cap=1)
    d.send("last", "明天还来吗？", 610)
    d.step(910)
    assert not bridge.claim(d.data, d.poll())
    assert d.effects()[-1] == ("reply.create", "quota")


def test_withdrawal_before_handoff_moves_deadline_to_second_inbound(auto):
    d = auto
    with d.db:
        d.db.execute("UPDATE messages SET deleted=1 WHERE id='one'")
    d.step(301)
    assert not bridge.claim(d.data, d.poll())
    d.step(359)
    assert not bridge.claim(d.data, d.poll())
    d.step(360)
    first = bridge.claim(d.data, d.poll())
    assert first and first["due_ms"] == d.clock() + 60000


def test_verified_late_receipt_not_lost_after_a_day(auto):
    d = auto
    item = bridge.claim(d.data, d.poll())
    d.step(333)
    assert d.effects() == [("reply.create", "unknown")]
    assert apple.receipt(d.data, item["delivery"], "created")
    d.step(90000)
    assert d.effects() == [("reply.create", "created")]


def test_game_fact_and_decision_must_agree(auto):
    d = auto
    d.send("response", "好，今晚八点一起玩游戏！", 306, owner=True)
    d.step(306)
    with d.db:
        d.db.execute("""UPDATE social_audits SET data=json_set(data,'$.proposal.intent','observe')
            WHERE mode='live'""")
    assert not bridge.claim(d.data, d.poll())
    assert ("game.create", "review") in d.effects()
