"""No real Beeper, AI or Apple connections. Exercise normal reader and SQLite transitions."""

import pytest
import test_social_lifecycle as life
from test_wechat_listener import KEY, START, drain, message, sync

from beeper_personal import social_grants, social_poll
from beeper_personal import social_scheduler as schedule
from beeper_personal.archive_api import PageNotReady

pytest_plugins = ("test_wechat_listener",)
demo = life.demo


@pytest.fixture
def idle(ctx):
    archive, api, reader, now, pid = ctx
    with archive.db:
        social_poll.ensure(archive.db)
        archive.db.execute("CREATE TABLE social_windows(account_id,chat_id,state,due_ms)")
        archive.db.execute("CREATE TABLE social_events(account_id,chat_id,phase,due_ms,last_ts)")
    drain(reader)
    return archive, api, reader, now, pid


def lane(a, now):
    rows = social_poll.scheduler(a.db, private=True, now_ms=now[0] * 1000)["rows"]
    assert len(rows) == 1
    return rows[0]


def test_idle_sweep_catalog_change_is_atomic_even_from_another_writer(idle):
    a, api, s, now, _ = idle
    assert lane(a, now)["priority"] == "P4"
    assert social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)
    # Another archive job may discover the change before the reader's own refresh.
    now[0] += 3
    a.update_catalog("a", "WeChat", {"chat": dict(api.get_chat("chat"), lastActivity="later")})
    assert not social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)
    assert lane(a, now)["priority"] == "P0"
    api.items.insert(0, message("new", "test", 3))
    assert s.step()
    assert lane(a, now)["priority"] == "P3"
    assert social_poll.fresh(a.db, *KEY, now[0] * 1000, now[0] * 1000)
    assert a.db.execute("SELECT count(*) FROM social_check_log").fetchone()[0] == 2


def test_downgrade_wake_and_deduplication(idle):
    a, _api, s, now, _ = idle
    now[0] += 8 * 86400
    drain(s)
    assert lane(a, now)["priority"] == "P5"
    now[0] += 1
    stamp = now[0] * 1000
    with a.db:
        a.db.execute("INSERT INTO social_events VALUES(?,?,'requested',NULL,?)", (*KEY, stamp))
    s.poll.tick(stamp)
    assert lane(a, now)["priority"] == "P2"
    assert lane(a, now)["waiting_ms"] == 0
    with a.db:
        a.db.execute("INSERT INTO social_windows VALUES(?,?,'open',?)", (*KEY, stamp + 120000))
    now[0] += 1
    drain(s)
    assert lane(a, now)["priority"] == "P1"
    assert lane(a, now)["interval_seconds"] == 15
    with a.db:
        a.db.execute("UPDATE social_windows SET state='answered'")
        a.db.execute("UPDATE social_events SET phase='accepted',due_ms=?", (stamp + 3600000,))
    now[0] += 1
    drain(s)
    assert lane(a, now)["priority"] == "P5" and lane(a, now)["deadline_ms"] == stamp + 3600000
    before = a.db.execute("SELECT count(*) FROM social_check_log").fetchone()[0]
    for _ in range(4):
        s.event({"type": "message.upserted", "chatID": "chat", "ids": []})
    assert lane(a, now)["priority"] == "P0"
    drain(s)
    assert a.db.execute("SELECT count(*) FROM social_check_log").fetchone()[0] == before + 1
    now[0] = stamp // 1000 + 3540
    s.poll.tick(now[0] * 1000)
    assert lane(a, now)["priority"] == "P0"
    assert s.step()
    assert lane(a, now)["priority"] == "P1"
    now[0] += 60
    s.poll.tick(now[0] * 1000)
    assert lane(a, now)["priority"] == "P0"
    drain(s)
    now[0] += 61
    drain(s)
    assert lane(a, now)["priority"] == "P5"


def test_repeated_offline_does_not_force_rescans_and_reconnect_keeps_p1(idle):
    a, _, s, now, _ = idle
    with a.db:
        a.db.execute("INSERT INTO social_windows VALUES(?,?,'open',?)", (*KEY, now[0] * 1000 + 300000))
    for _ in range(4):
        now[0] += 1
        s.event({"type": "offline"})
        drain(s)
        assert not social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)
    assert a.db.execute("SELECT count(*) FROM social_check_log").fetchone()[0] == 1
    s.event({"type": "subscriptions.updated"})
    assert s.step()
    assert lane(a, now)["priority"] == "P1"
    assert social_poll.fresh(a.db, *KEY, now[0] * 1000, now[0] * 1000)


def test_partial_backoff_survives_restart_and_ws_does_not_spin(idle):
    a, api, s, now, _ = idle
    now[0] += 1
    real = api.message_page

    def missing(*args):
        raise PageNotReady()

    api.message_page = missing
    event = {"type": "message.upserted", "chatID": "chat", "ids": []}
    s.event(event)
    drain(s)
    assert lane(a, now)["status"] == "backoff"
    api.message_page = real
    s = sync(a, api)
    s.event({"type": "subscriptions.updated"})
    s.event(event)
    now[0] += 1
    drain(s)
    assert lane(a, now)["status"] == "backoff"
    now[0] += 1
    drain(s)
    assert lane(a, now)["status"] == "scheduled" and social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)


def test_ambiguous_peer_cannot_own_a_private_queue(idle):
    a, _, s, now, _ = idle
    a.upsert(KEY, [message("unrelated", "x", 0, senderID="other")])
    now[0] += 31
    drain(s)
    assert not schedule.targets(a.db)
    assert not social_poll.scheduler(a.db, private=True, now_ms=now[0] * 1000)["rows"]


def test_unanswered_reminder_drops_priority_after_revocation(demo):
    d = demo
    gid = d.authorize()
    assert not schedule.signals(d.db, d.clock())
    d.send("1", "test", 0)
    d.check(0)
    assert schedule.signals(d.db, d.clock())[KEY].reason == "未回复计时"
    d.check(301)
    assert schedule.signals(d.db, d.clock())[KEY].reason == "待勾选回复提醒"
    with d.db:
        social_grants.revoke(d.db, gid, d.clock() + 1)
    assert KEY not in schedule.signals(d.db, d.clock() + 1)


def test_reclassifying_a_long_idle_chat_does_not_backdate_wait(idle):
    a, _, s, now, _ = idle
    now[0] = START + 600
    with a.db:
        a.db.execute("INSERT INTO social_events VALUES(?,?,'requested',NULL,?)", (*KEY, now[0] * 1000))
    s.poll.tick(now[0] * 1000)
    assert lane(a, now)["status"] == "queued"
    assert lane(a, now)["waiting_ms"] == 0
    now[0] += 9
    summary = social_poll.scheduler(a.db, now_ms=now[0] * 1000)
    assert summary["queues"][2]["overdue"] == summary["overdue"] == 1
    assert summary["queues"][2]["oldest_wait_ms"] == 9000
    assert s.step()
    assert lane(a, now)["last_wait_ms"] == 9000


def test_catalog_change_during_read_requires_a_second_pass(idle):
    a, api, s, now, _ = idle
    now[0] += 1
    real = api.message_page

    def read(*args):
        result = real(*args)
        api.message_page = real
        a.update_catalog("a", "WeChat", {"chat": {**api.get_chat("chat"), "lastActivity": "moved"}})
        return result

    api.message_page = read
    s.event({"type": "message.upserted", "chatID": "chat"})
    assert s.step()
    assert not social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)
    assert lane(a, now)["priority"] == "P0"
    assert s.step()
    assert social_poll.fresh(a.db, *KEY, 0, now[0] * 1000)
    assert not s.step()


def test_startup_waits_for_subscription_ack_before_fanout(idle):
    from queue import Queue

    from beeper_personal.sync import _wait_for_subscription

    a, api, _, _, _ = idle
    s = sync(a, api)
    frames = Queue()
    frames.put({"type": "hello"})
    frames.put({"type": "subscriptions.updated"})
    _wait_for_subscription(s, frames)
    assert s.ws == "online" and frames.empty()
    drain(s)
    assert not a.db.execute("SELECT 1 FROM social_check_log WHERE result='offline'").fetchone()
    s = sync(a, api)
    frames.put({"type": "offline"})
    _wait_for_subscription(s, frames)
    assert s.ws == "offline"
