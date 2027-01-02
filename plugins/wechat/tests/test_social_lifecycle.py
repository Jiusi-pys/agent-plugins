"""Synthetic private-chat timeline. No real identity, Apple client or message sender."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_wechat_listener import KEY, START, message

from beeper_personal import social_context as context
from beeper_personal import social_grants as grants
from beeper_personal import social_lifecycle as life
from beeper_personal import social_triage as triage
from beeper_personal.followup_rules import intake_mode
from beeper_personal.followup_store import connect
from beeper_personal.queue import Queue

pytest_plugins = ("test_wechat_listener",)
T = START + 8 * 3600
EIGHT = (T + 7200) * 1000


@pytest.fixture
def demo(ctx, tmp_path):
    a, _, _, now, person = ctx
    db = a.db
    now[0] = T

    def clock():
        return now[0] * 1000

    with db:
        db.execute("DELETE FROM person_tags")
        db.execute("INSERT INTO person_tags VALUES (?,'classmate',0)", (person,))
    triage.enable(db, clock())
    assert intake_mode(db, person) == "notify_only"

    def authorize(**kw):
        payload = {
            "person_id": person,
            "account_id": "a",
            "chat_id": "chat",
            "capabilities": list(grants.CAPABILITIES),
            "expires_ms": clock() + 86400000,
            "wait_minutes": 5,
            "daily_cap": 8,
        }
        with db:
            token = grants.preview(db, {**payload, **kw}, clock())["token"]
            return grants.approve(db, token, clock())["id"]

    def send(mid, text, sec, *, owner=False, **params):
        now[0] = max(T + sec, now[0])
        a.upsert(
            KEY,
            [
                message(
                    mid,
                    text,
                    8 * 3600 + sec,
                    isSender=owner,
                    senderID="self" if owner else "friend",
                    **params,
                )
            ],
        )

    def check(sec, fresh=True, extract=context.fallback):
        now[0] = T + sec
        if fresh:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO meta VALUES ('ws','online'),('heartbeat',?)", (str(now[0]),)
                )
                db.execute(
                    "INSERT OR REPLACE INTO social_polls(account_id,chat_id,checked_ms) VALUES('a','chat',?)",
                    (clock(),),
                )
        life.reconcile(db, clock())
        if extract:
            for _ in range(20):
                if not life.analyze_one(db, clock=clock, extract=extract):
                    break
            else:
                pytest.fail("analysis did not settle")
        life.reconcile(db, clock())
        return life.overview(db)

    def effects():
        return [
            tuple(row) for row in db.execute("SELECT capability,state FROM social_effects ORDER BY id")
        ]

    yield SimpleNamespace(
        db=db,
        person=person,
        clock=clock,
        now=now,
        authorize=authorize,
        send=send,
        check=check,
        effects=effects,
        path=tmp_path / "archive.sqlite3",
    )
    assert not db.execute("SELECT 1 FROM followups").fetchone()
    assert intake_mode(db, person) != "planning"


def test_classmate_two_purposes_and_idempotent_replay(demo):
    d = demo
    d.authorize()
    d.send("m1", "今晚八点玩游戏吗？", 0)
    assert d.check(0)["events"][0]["phase"] == "proposed"
    d.send("m2", "在吗", 100)
    d.send("m1", "今晚八点玩游戏吗？", 0)
    assert d.check(299)["windows"][0]["due_ms"] == (T + 300) * 1000
    assert not d.check(300, False)["effects"]
    assert d.check(300)["effects"][0]["alarm_ms"] == (T + 360) * 1000
    d.send("r", "好，今晚八点一起玩游戏！", 360, owner=True)
    d.check(360)
    triage.enable(d.db, d.clock())
    d.send("r", "好，今晚八点一起玩游戏！", 360, owner=True)
    result = d.check(370)
    assert d.effects() == [
        ("reply.create", "simulated"),
        ("reply.complete", "simulated"),
        ("game.create", "simulated"),
    ]
    assert result["windows"][0]["state"] == "answered"
    game, close, original = sorted(result["effects"], key=lambda x: x["id"], reverse=True)
    assert original["completed_ms"] == (T + 360) * 1000
    assert close["original_id"] == original["id"] and game["alarm_ms"] == game["due_ms"] == EIGHT
    assert not result["automatic_writes"] and result["list"] == "社交"
    assert d.db.execute("SELECT count(*) FROM social_inputs").fetchone()[0] == 3


@pytest.mark.parametrize(
    ("answer", "phase"),
    [
        ("没空，不玩", "declined"),
        ("再看看", "tentative"),
        ("今晚取消吧", "cancelled"),
        ("好，八点见！", "accepted"),
    ],
)
def test_ack_is_not_a_commitment(demo, answer, phase):
    d = demo
    d.authorize()
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.check(0)
    d.send("2", answer, 100, owner=True)
    assert d.check(300)["events"][0]["phase"] == phase
    assert d.effects() == ([("game.create", "simulated")] if phase == "accepted" else [])


def test_no_retroactive_grant_or_implicit_plan(demo):
    d = demo
    d.send("1", "今晚八点玩游戏吗？", 0)
    assert d.check(1)["events"][0]["phase"] == "proposed"
    d.authorize()
    d.send("2", "好，八点见！", 400, owner=True)
    result = d.check(400)
    assert result["events"][0]["phase"] == "accepted"
    assert not result["windows"] and not result["effects"]


def test_revoke_replace_and_independent_close_capability(demo):
    d = demo
    gid = d.authorize()
    d.send("1", "你好", 0)
    d.check(0)
    with d.db:
        grants.revoke(d.db, gid, d.clock() + 1)
    assert not d.check(301)["effects"]
    d.authorize(capabilities=["reply.create"])
    d.send("2", "你好", 302)
    assert d.check(602)["windows"][0]["state"] == "notified"
    d.send("3", "收到", 604, owner=True)
    assert d.check(605)["windows"][0]["state"] == "answered"
    assert d.effects() == [("reply.create", "simulated")]


def test_withdrawal_recalculates_then_cancels(demo):
    d = demo
    d.authorize()
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.send("2", "在吗", 30)
    d.check(30)
    d.send("1", "", 0, isDeleted=True)
    res = d.check(300)
    assert res["windows"][0]["due_ms"] == (T + 330) * 1000
    assert any(e["phase"] == "review" for e in res["events"])
    d.send("2", "", 30, isDeleted=True)
    assert d.check(330)["windows"][0]["state"] == "withdrawn"
    assert not d.effects()


def test_concurrent_deadlines_and_late_reply(demo):
    d = demo
    d.authorize()
    d.send("1", "在吗", 0)
    d.check(0)
    ms = (T + 300) * 1000
    with d.db:
        d.db.execute("UPDATE social_polls SET checked_ms=?", (ms,))
        d.db.execute("UPDATE meta SET value=? WHERE key='heartbeat'", (str(ms // 1000),))

    def worker(_):
        with connect(d.path, write=True) as db:
            life.reconcile(db, ms)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(worker, range(12)))
    assert d.effects() == [("reply.create", "simulated")]
    d.check(1800)
    d.send("2", "收到", 1801, owner=True)
    d.check(1801)
    assert d.effects() == [("reply.create", "simulated"), ("reply.complete", "simulated")]


def test_outbox_echo_and_uncertain_origin_do_not_answer(demo):
    d = demo
    d.authorize()
    d.send("1", "在吗", 0)
    d.check(0)
    q = Queue(d.path.with_name("outbox.sqlite3"))
    with q.db() as db:
        db.execute(
            """INSERT INTO jobs(id,account_id,chat_id,network,title,text,due,created,updated,state,message_id)
          VALUES('test','a','chat','WeChat','demo','好',?,?,?,'sent','r')""",
            (T, T, T),
        )
    d.send("r", "好", 30, owner=True)
    d.send("b", "[自动回复]好", 40, owner=True)
    assert d.check(300)["windows"][0]["state"] == "notified"


def test_reconcile_offline_and_too_late(demo):
    d = demo
    d.authorize()
    d.send("1", "在吗", 0)
    d.check(0)
    assert not d.check(301, False)["effects"]
    assert d.check(1201)["windows"][0]["state"] == "expired"
    assert not d.effects()


def test_revoke_during_model_call_and_changed_evidence(demo):
    d = demo
    gid = d.authorize()
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.check(0)
    d.send("2", "好，八点见！", 60, owner=True)

    def extract(payload):
        assert not d.db.in_transaction
        with d.db:
            grants.revoke(d.db, gid, d.clock())
        return context.fallback(payload)

    assert d.check(60, extract=extract)["events"][0]["phase"] == "accepted"
    assert not d.effects()
    d.send("2", "", 60, owner=True, isDeleted=True)
    assert d.check(90)["events"][0]["phase"] == "review"


def test_daily_limit_and_reschedule_preserve_original(demo):
    d = demo
    d.authorize(daily_cap=2)
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.check(300)
    d.send("2", "好，八点见！", 360, owner=True)
    d.check(360)
    assert d.effects()[-1] == ("game.create", "quota")
    assert sum(s == "simulated" for _, s in d.effects()) == 2


def test_change_time_and_cancel_same_event(demo):
    d = demo
    d.authorize()
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.check(0)
    d.send("2", "好，八点见！", 20, owner=True)
    first = d.check(20)["events"][0]
    d.send("3", "改到今晚九点吧", 60)
    later = d.check(60)["events"][0]
    assert later["id"] == first["id"] and later["due_ms"] == EIGHT
    assert later["proposed_ms"] == EIGHT + 3600000
    d.send("4", "今晚取消吧", 100, owner=True)
    final = d.check(100)
    assert len(final["events"]) == 1 and final["events"][0]["phase"] == "cancelled"
    assert d.effects() == [("game.create", "review")]


@pytest.mark.parametrize("terminal", ["expired", "withdrawn"])
def test_new_arrival_after_window_terminates(demo, terminal):
    d = demo
    d.authorize()
    d.send("1", "在吗", 0)
    d.check(0)
    if terminal == "withdrawn":
        d.send("1", "", 0, isDeleted=True)
    assert d.check(1300)["windows"][0]["state"] == terminal
    d.send("2", "新问题", 1310)
    assert d.check(1310)["windows"][0]["state"] == "open"
    assert d.check(1610)["windows"][0]["state"] == "notified"
    assert len(d.effects()) == 1


def test_paginated_reply_cannot_overtake_proposal(demo):
    d = demo
    d.authorize()
    with d.db:
        d.db.execute("UPDATE chats SET catchup='page2'")
    d.send("r", "好，八点见！", 120, owner=True)
    assert d.check(120)["backlog"] == 1
    d.send("1", "今晚八点玩游戏吗？", 0)
    with d.db:
        d.db.execute("UPDATE chats SET catchup=NULL")
    assert d.check(121)["events"][0]["phase"] == "accepted"
    assert d.effects() == [("game.create", "simulated")]
    d.send("2", "今晚八点玩游戏吗？", 30)
    assert len(d.check(122)["events"]) == 1


def test_same_timestamp_as_deadline_reply_priority_and_redaction(demo):
    d = demo
    d.authorize()
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.check(0)
    d.send("2", "今晚不玩", 300, owner=True)
    result = d.check(300)
    assert not result["effects"] and result["windows"][0]["state"] == "answered"
    assert "今晚" not in str(result)
    d.send("2", "", 300, owner=True, isDeleted=True)
    assert not d.check(400)["effects"]


def test_excluded_period_never_enters_context(demo):
    d = demo
    with d.db:
        d.db.execute("INSERT INTO person_tags VALUES (?,'merchant',0)", (d.person,))
    d.send("1", "今晚八点玩游戏吗？", 0)
    with d.db:
        d.db.execute("DELETE FROM person_tags WHERE tag_id='merchant'")
    d.send("1", "今晚八点玩游戏吗？", 0)
    d.send("2", "好", 1, owner=True)
    assert not d.check(2)["events"]
    assert d.db.execute("SELECT count(*) FROM social_inputs WHERE valid=1").fetchone()[0] == 1
