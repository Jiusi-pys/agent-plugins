"""SQLite ingress, transport isolation and sliding Apple checks, all synthetic."""

from datetime import UTC, datetime

import pytest
import test_social_lifecycle as fixtures
from test_wechat_listener import KEY, drain, message

from beeper_personal import apple_actions as apple
from beeper_personal import (
    social_apple,
    social_buffer,
    social_context,
    social_grants,
    social_lifecycle,
    social_scheduler,
    social_transport,
)
from beeper_personal.sync import Sync
from beeper_personal.wechat_listener import WeChatInbox, transaction

pytest_plugins = ("test_wechat_listener",)
demo = fixtures.demo


def enable(d, tag="classmate"):
    with transaction(d.db):
        d.db.execute("DELETE FROM person_tags")
        d.db.execute("INSERT INTO person_tags VALUES (?,?,0)", (d.person, tag))
        social_buffer.install(d.db, d.clock())


def frame(mid, **kw):
    return {
        "type": "message.upserted",
        "chatID": "chat",
        "ids": [mid],
        "entries": [message(mid, "你好", 8 * 3600, **kw)],
    }


@pytest.mark.parametrize("tag", ["classmate", "friend", "close_friend"])
def test_sliding_timer_and_one_open_reminder(demo, tag):
    d = demo
    enable(d, tag)
    d.authorize()
    d.send("1", "晚上玩游戏吗", 0)
    d.send("2", "八点呢", 100)
    d.send("1", "晚上玩游戏吗", 0)
    social_scheduler.tick(d.db, d.clock())
    assert d.check(300)["windows"][0]["due_ms"] == d.clock() + 100000
    assert not d.check(399)["effects"]
    assert len(d.check(400)["effects"]) == 1
    d.send("3", "在吗", 410)
    assert len(d.check(710)["effects"]) == 1
    d.send("4", "好，今晚八点一起玩游戏", 720, owner=True)
    social_scheduler.tick(d.db, d.clock())
    d.check(720)
    assert d.effects()[:2] == [("reply.create", "simulated"), ("reply.complete", "simulated")]
    inputs = d.db.execute("SELECT count(*),sum(attempts) FROM social_inputs").fetchone()
    assert tuple(inputs) == (4, 4 if tag == "close_friend" else 0)
    if tag != "close_friend":
        assert len(d.effects()) == 2
        assert (
            d.db.execute(
                "SELECT count(*) FROM social_audits WHERE json_extract(data,'$.engine')='local'"
            ).fetchone()[0]
            == 4
        )
        assert not d.db.execute("SELECT 1 FROM message_work").fetchone()


def test_retract_last_message_rewinds_and_reply_cancels(demo, ctx):
    d = demo
    enable(d)
    d.authorize()
    d.send("1", "第一条", 1)
    d.send("2", "第二条", 190)
    assert d.check(200)["windows"][0]["due_ms"] == d.clock() + 290000
    ctx[0].delete(KEY, ["2"])
    assert d.check(201)["windows"][0]["due_ms"] == d.clock() + 100000
    d.send("3", "看到", 300, owner=True)
    assert not d.check(400)["effects"]


@pytest.mark.parametrize("tag", ["merchant", "stranger", "friend", "close_friend"])
def test_force_ingress_and_filter(demo, ctx, tag):
    d = demo
    a, api, _, _, _ = ctx
    enable(d, tag)
    before = len(api.calls)
    for _ in range(2):
        social_transport.persist(a, frame("777"))
    assert len(api.calls) == before
    assert d.db.execute("SELECT count(*) FROM messages WHERE id='777'").fetchone()[0] == 1
    assert d.db.execute("SELECT count(*) FROM social_ingress").fetchone()[0] == 0
    assert d.db.execute("SELECT count(*) FROM social_inputs").fetchone()[0] == int(
        tag in ("friend", "close_friend")
    )
    assert d.db.execute("SELECT count(*) FROM message_work").fetchone()[0] == int(tag == "close_friend")
    assert social_buffer.progress(d.db, d.person)["latest_message_ms"] == (
        None if tag == "merchant" else d.clock()
    )
    social_scheduler.tick(d.db, d.clock())
    d.check(1)
    assert d.db.execute("SELECT count(*) FROM social_inputs WHERE attempts>0").fetchone()[0] == int(
        tag == "close_friend"
    )
    assert len(api.calls) == before


def test_canonical_recovery_and_no_periodic_beeper_calls(demo, ctx):
    d = demo
    a, api, _, now, _ = ctx
    enable(d)

    class Counting(type(api)):
        count = 0

        def message_page(self, cid, cursor):
            self.count += 1
            return super().message_page(cid, cursor)

    api = Counting()
    event = frame("88", accountID="wrong")
    social_transport.persist(a, event)
    assert not d.db.execute("SELECT 1 FROM messages WHERE id='88'").fetchone()
    api.items[:0] = frame("88")["entries"]
    s = Sync(a, api, {"WeChat"}, inbox=WeChatInbox(a))
    s.event({"type": "subscriptions.updated"})
    now[0] += 6
    drain(s)
    assert not d.db.execute("SELECT 1 FROM social_ingress").fetchone()
    assert d.db.execute("SELECT count(*) FROM social_inputs").fetchone()[0] == 1
    count = api.count
    for _ in range(121):
        now[0] += 30
        social_scheduler.tick(d.db, d.clock())
        social_lifecycle.reconcile(d.db, d.clock())
        drain(s)
    assert count >= 1 and api.count == count


def test_exactly_once_bidirectional_watermark(demo):
    d = demo
    enable(d, "close_friend")
    calls = []
    for i in range(4):
        d.send(str(i), "收到", 10, owner=i % 2 == 1)
    for _ in range(3):
        social_scheduler.tick(d.db, d.clock())
        d.check(11, extract=lambda p: calls.append(p["msg_pk"]) or social_context.fallback(p))
    assert len(set(calls)) == len(calls) == 4
    progress = social_buffer.progress(d.db, d.person)
    assert progress["last_analyzed_ms"] == d.clock()
    assert progress["latest_message_ms"] == progress["last_analyzed_message_ms"] == d.clock() - 1000
    assert progress["latest_pk"] == progress["analyzed_pk"]
    d.send("late", "补录", 5)
    social_scheduler.tick(d.db, d.clock())
    d.check(12, extract=lambda p: calls.append(p["msg_pk"]) or social_context.fallback(p))
    assert len(set(calls)) == len(calls) == 5
    assert social_buffer.progress(d.db, d.person)["latest_pk"] == progress["latest_pk"]


def test_delayed_mac_claim_rechecks_sliding_deadline(demo, monkeypatch):
    d = demo
    enable(d)
    data = d.path.parent
    monkeypatch.setattr(apple, "_now", d.clock)
    pin = "fa" * 16

    def claim():
        with d.db:
            d.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('social_context_heartbeat',?)", (str(d.clock()),)
            )
        slot = apple.open_poll(
            data,
            {
                "bridge_version": apple.VERSION,
                "checked_at": datetime.fromtimestamp(d.clock() / 1000, UTC).isoformat(),
                "authorization": "full",
                "accessible_lists": 2,
                "writable_lists": 2,
                "icloud_lists": 2,
                "social_writable": True,
                "binding": pin,
                "write_enabled": True,
            },
        )
        return social_apple.claim(data, slot)

    with d.db:
        spec = {
            "execution": "apple",
            "person_id": d.person,
            "account_id": "a",
            "chat_id": "chat",
            "capabilities": ["reply.create", "reply.complete"],
            "expires_ms": d.clock() + 86400000,
        }
        draft = social_grants.preview(d.db, spec, d.clock(), binding=pin)
        social_grants.approve(d.db, draft["token"], d.clock(), binding=pin)
    d.send("1", "你好", 0)
    d.check(300)
    assert d.effects() == [("reply.create", "apple_pending")]
    d.send("2", "看到吗", 301)
    assert not claim()
    d.check(600)
    assert not claim()
    for at in (602, 800, 1050):
        d.send(str(at), "再来一条", at)
        d.check(at)
    d.check(1201)
    assert not claim()
    d.check(1350)
    item = claim()
    assert item["op"] == "create" and item["binding"] == pin and item["due_ms"] > d.clock()
    assert apple.receipt(data, item["delivery"], "created")
    d.send("3", "没回复吗", 1362)
    d.check(1662)
    assert not claim()
    d.send("4", "在的", 1665, owner=True)
    d.check(1665)
    d.check(2700)
    check = claim()
    assert check["op"] == "complete" and check["origin_id"] == item["request_id"]
    assert apple.receipt(data, check["delivery"], "completed")
    d.check(2701)
    assert d.effects() == [("reply.create", "created"), ("reply.complete", "completed")]


def test_complete_ws_reaches_ai_without_http_even_after_duplicate(demo, ctx, monkeypatch):
    from queue import Queue

    d = demo
    a, api, _, _, _ = ctx
    enable(d, "close_friend")
    q = Queue()
    monkeypatch.setattr(social_transport, "Archive", lambda path: type(a)(path, clock=a.clock))

    def emit(token, sink):
        sink.put(frame("42"))
        sink.put(frame("42"))
        noids = frame("43")
        del noids["ids"]
        sink.put(noids)

    social_transport.listen("fake", q, d.path, emit)
    assert q.empty()
    assert not d.db.execute("SELECT 1 FROM social_poll_pending").fetchone()
    social_scheduler.tick(d.db, d.clock())
    d.check(1, fresh=False)
    assert not api.calls
    assert d.db.execute("SELECT count(*) FROM social_inputs WHERE state='done'").fetchone()[0] == 2


def test_unresolved_hint_preserved_during_stale_head_or_lookup(demo, ctx):
    d = demo
    a, api, _, _, _ = ctx
    enable(d)
    evt = frame("93")
    evt["entries"] = []

    class Race(type(api)):
        def message_page(self, cid, cursor):
            social_transport.persist(a, evt)
            return frame("93")["entries"], None

        def lookup(self, cid, mid):
            social_transport.persist(a, {"type": "message.deleted", "chatID": "chat", "ids": [mid]})
            return frame("93")["entries"][0]

    s = Sync(a, Race(), {"WeChat"}, inbox=WeChatInbox(a))
    s.keys = {"chat": [KEY]}
    a.page(s.api, KEY)
    assert not d.db.execute("SELECT 1 FROM messages WHERE id='93'").fetchone()
    s.edits[(KEY, "93")] = None
    s.lookup()
    assert (
        d.db.execute("SELECT kind FROM social_ingress WHERE message_id='93'").fetchone()[0]
        == "message.deleted"
    )
    assert not d.db.execute("SELECT 1 FROM social_inputs").fetchone()


@pytest.mark.parametrize(
    "stamp,expected",
    [(22 * 3600 + 59 * 60 + 10, True), (22 * 3600 + 59 * 60 + 51, False), (23 * 3600, False)],
)
def test_alarm_margin_respects_actual_quiet_hours(demo, stamp, expected):
    d = demo
    enable(d)
    d.authorize()
    sec = stamp - 18 * 3600
    d.send("1", "你好", sec - 300)
    d.check(sec)
    assert bool(d.effects()) == expected
