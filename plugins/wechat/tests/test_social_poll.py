"""Synthetic archive, no live clients, no model and no side effects."""

import sys
from types import SimpleNamespace

import pytest
from test_wechat_listener import KEY, START, drain, message, sync

from beeper_personal import social_poll as poll
from beeper_personal.archive_api import PageNotReady
from beeper_personal.beeper import Unavailable

pytest_plugins = ("test_wechat_listener",)


@pytest.fixture
def watcher(ctx, monkeypatch):
    a, api, s, now, uid = ctx
    db = a.db
    clock = lambda: now[0] * 1000
    assert not poll.enabled(db) and not poll.fresh(db, *KEY, 0, clock())
    with db:
        poll.ensure(db)
        poll.ensure(db)
        db.execute("CREATE TABLE social_windows(account_id,chat_id,state,due_ms)")
        # Keep this fixture on the 30-second event lane; a quiet chat has its own tests.
        db.execute("CREATE TABLE social_events(account_id,chat_id,phase,due_ms,last_ts)")
        db.execute("INSERT INTO social_events VALUES(?,?,'requested',NULL,?)", (*KEY, clock()))
        db.execute("CREATE TABLE captured(id,ts,is_sender,edited,deleted,received_ms)")

    def capture(conn, row, now_ms):
        assert db is conn and db.in_transaction and now_ms == clock()
        assert (row["account_id"], row["chat_id"]) == KEY
        if row["ts"] >= START * 1000 or row["deleted"]:
            conn.execute(
                "INSERT INTO captured VALUES(?,?,?,?,?,?)",
                (row["id"], row["ts"], row["is_sender"], row["edited_at"], row["deleted"], now_ms),
            )

    monkeypatch.setitem(
        sys.modules, "beeper_personal.social_lifecycle", SimpleNamespace(capture=capture)
    )
    pages = []

    def page(cid, cursor):
        pages.append((now[0] - START, cid, cursor))
        return api.items, None

    api.message_page = page
    drain(s)
    assert poll.fresh(db, *KEY, clock(), clock())
    assert pages == [(0, KEY[1], None)]
    return SimpleNamespace(
        a=a,
        s=s,
        api=api,
        db=db,
        now=now,
        uid=uid,
        pages=pages,
        clock=clock,
        fresh=lambda since=0: poll.fresh(db, *KEY, since, clock()),
        ids=lambda: {r[0] for r in db.execute("SELECT id FROM captured")},
    )


def test_bidirectional_poll_even_if_old_work_is_claimed(watcher):
    t = watcher
    t.api.items.insert(0, message("in", "今晚开黑吗？", 1))
    t.now[0] += 29
    drain(t.s)
    assert len(t.pages) == 1 and not t.ids()
    t.now[0] += 1
    assert t.s.step() and t.ids() == {"in"}
    with t.db:
        assert t.db.execute("UPDATE message_work SET state='claimed' WHERE state='ready'").rowcount == 1
    t.api.items.insert(0, message("out", "好", 35, isSender=True, senderID="owner"))
    t.now[0] += 30
    drain(t.s)
    assert t.ids() == {"in", "out"} and t.fresh(t.clock())
    assert [p[0] for p in t.pages] == [0, 30, 60]
    assert not t.api.calls
    assert poll.stats(t.db, t.clock()) == {
        "interval_seconds": 30,
        "strategy": "adaptive",
        "queued": 0,
        "overdue": 0,
        "enabled": True,
        "online": True,
        "tracked": 1,
        "verified": 1,
        "last_checked_ms": t.clock(),
    }
    assert t.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 3


def test_deadline_head_must_start_after_deadline(watcher):
    t = watcher
    due = t.clock() + 7100
    with t.db:
        t.db.execute("INSERT INTO social_windows VALUES(?,?,'open',?)", (*KEY, due))
    t.now[0] += 7
    assert not t.fresh(due)
    drain(t.s)
    assert len(t.pages) == 1
    t.api.items.insert(0, message("out", "好", 7, isSender=True, senderID="owner"))
    t.now[0] += 1
    # Pending legacy work cannot run first at a deadline.
    t.s.inbox.advance = lambda _: pytest.fail("late recheck")
    assert t.s.step()
    assert t.ids() == {"out"} and t.fresh(due)
    assert not t.fresh(t.clock() + 1)
    assert not poll.fresh(t.db, *KEY, due, t.clock() + 26_000)  # reader heartbeat expired
    t.a.meta(heartbeat=t.now[0] + 46)
    assert not poll.fresh(t.db, *KEY, due, t.clock() + 46_000)  # head itself expired


def test_incomplete_then_restart_and_recheck(watcher):
    t = watcher
    first = message("new", "今晚开黑？", 10)
    original = t.api.items.copy()

    def broken(_, cursor):
        if cursor:
            raise PageNotReady()
        return [first], "older"

    t.api.items.insert(0, first)
    t.api.message_page = broken
    t.now[0] += 30
    assert t.s.step() and t.a.chat(KEY)["catchup"]
    assert not t.fresh()
    drain(t.s)
    assert not t.fresh()
    t.now[0] += 2
    s = sync(t.a, t.api)
    s.event({"type": "subscriptions.updated"})
    t.api.items.insert(0, message("reply", "好", 32, isSender=True, senderID="owner"))
    t.api.message_page = lambda _, cursor: (original, None) if cursor else (t.api.items, "older")
    assert s.step() and not t.a.chat(KEY)["catchup"]
    assert not t.fresh()  # continuation alone never certifies a head
    assert s.step() and t.fresh(t.clock()) and "reply" in t.ids()


def test_ws_reconnect_and_unresolved_hint(watcher):
    t = watcher
    t.s.event({"type": "offline"})
    assert not t.fresh()
    t.now[0] += 30
    drain(t.s)
    assert len(t.pages) == 2 and not t.fresh()
    t.s.event({"type": "subscriptions.updated"})
    assert not t.fresh()
    drain(t.s)
    assert t.fresh() and len(t.pages) == 3
    t.api.missing = True
    t.s.event({"type": "message.upserted", "chatID": "chat", "ids": ["delayed"]})
    assert not t.fresh()
    drain(t.s)
    assert not t.fresh()
    t.api.missing = False
    t.api.items.insert(0, message("delayed", "好", 30, isSender=True, senderID="owner"))
    t.now[0] += 30
    drain(t.s)
    assert t.fresh() and t.ids() == {"delayed"}
    t.a.meta(last_error="catalog")
    assert not t.fresh()


def test_scope_exclusions_and_offline_account(watcher):
    t = watcher
    t.api.accounts = lambda: [{"accountID": "a", "network": "WeChat", "status": "disconnected"}]
    t.now[0] += 60
    drain(t.s)
    assert not t.fresh()
    with t.db:
        t.db.execute("INSERT INTO person_tags VALUES(?,'merchant',0)", (t.uid,))
    t.now[0] += 30
    drain(t.s)
    assert len(t.pages) == 2 and poll.stats(t.db, t.clock())["tracked"] == 0
    assert not t.fresh()


def test_archive_and_undelivered_are_not_replies_and_edits_are_captured(watcher):
    t = watcher
    t.api.items.insert(0, message("archive", "import", 1))
    assert not t.a.page(t.api, KEY, history=True)
    assert not t.ids()
    rows = [
        message(f"out{n}", "好", 2, isSender=True, senderID="owner", **status)
        for n, status in enumerate(
            (
                {"sendStatus": {"status": "FAIL_PERMANENT"}},
                {"sendStatus": {"status": "PENDING"}},
                {"isScheduled": True},
                {"sendStatus": {"status": "SUCCESS"}},
            )
        )
    ]
    t.a.upsert(KEY, rows)
    assert t.ids() == {"out3"}
    t.a.upsert(KEY, [dict(rows[1], sendStatus={"status": "SUCCESS"})])
    assert t.ids() == {"out1", "out3"}
    t.a.upsert(KEY, [message("edited", "改期", 3, editedTimestamp="2031-01-02T10:00:04+08:00")])
    t.a.delete(KEY, ["edited"])
    assert list(map(tuple, t.db.execute("SELECT edited,deleted FROM captured WHERE id='edited'"))) == [
        ("2031-01-02T10:00:04+08:00", 0),
        (None, 1),
    ]
    assert not t.db.execute("""SELECT 1 FROM message_work JOIN messages USING(msg_pk)
        WHERE messages.id='edited'""").fetchone()


def test_failed_head_and_atomic_rollback(watcher, monkeypatch):
    t = watcher
    t.api.items.insert(0, message("atomic", "hello", 1))
    t.now[0] += 30

    def fail(*_):
        raise Unavailable("synthetic")

    monkeypatch.setattr(sys.modules["beeper_personal.social_lifecycle"], "capture", fail)
    drain(t.s)
    assert not t.fresh() and not t.ids()
    assert t.a.chat(KEY)["head"] == "historical"
    assert not t.db.execute("SELECT 1 FROM messages WHERE id='atomic'").fetchone()


def test_real_grant_and_context_deadline_untangles_reply_from_claimed_inbound(ctx):
    """An owner reply delivered only by the deadline poll beats the five-minute timeout."""
    from beeper_personal import social_grants, social_lifecycle, social_triage

    a, api, s, now, uid = ctx
    db, start = a.db, START * 1000
    social_triage.enable(db, start)
    with db:
        db.execute("DELETE FROM person_tags WHERE person_id=?", (uid,))
        db.execute("INSERT INTO person_tags VALUES(?,'classmate',0)", (uid,))
        proposal = social_grants.preview(
            db,
            {
                "person_id": uid,
                "account_id": KEY[0],
                "chat_id": KEY[1],
                "capabilities": ["reply.create", "reply.complete"],
                "wait_minutes": 5,
                "expires_ms": start + 86_400_000,
            },
            start,
        )
        grant = social_grants.approve(db, proposal["token"], start)
        assert not grant["automatic_writes"]

    drain(s)
    # A silent contact with a grant gets no permanent high-frequency slot.
    # When WS misses an invite, a changed catalog entry wakes the contact at 60s.
    api.chat_page = lambda aid, cursor: ([dict(api.get_chat("chat"), lastActivity="changed")], None)
    api.items.insert(0, message("invite", "今晚八点玩游戏吗？", 9))
    for elapsed in range(30, 301, 30):
        now[0] = START + elapsed
        drain(s)
        social_lifecycle.reconcile(db, now[0] * 1000)
    due = start + 309_000
    assert tuple(db.execute("SELECT due_ms,state,grant_id FROM social_windows").fetchone()) == (
        due,
        "open",
        grant["id"],
    )
    assert db.execute("SELECT state FROM message_work").fetchone()[0] == "claimed"
    assert db.execute("SELECT count(*) FROM social_inputs").fetchone()[0] == 1
    now[0] += 9
    # Wake the lifecycle worker before Sync. The previous head was only seconds ago
    # but predates the deadline, so a simulation is still unsafe.
    assert not poll.fresh(db, *KEY, due, due)
    social_lifecycle.reconcile(db, due)
    assert not db.execute("SELECT 1 FROM social_effects").fetchone()
    api.items.insert(
        0,
        message(
            "owner", "好，八点见", 309, isSender=True, senderID="owner", sendStatus={"status": "SUCCESS"}
        ),
    )
    assert s.step() and poll.fresh(db, *KEY, due, due)
    social_lifecycle.reconcile(db, due)
    assert tuple(
        db.execute("""SELECT state,m.id FROM social_windows w
        JOIN messages m ON m.msg_pk=w.reply_pk""").fetchone()
    ) == ("answered", "owner")
    assert not db.execute("SELECT 1 FROM social_effects").fetchone()
    # Same two rows on reconnect. New model work and reminder actions stay deduplicated.
    s.event({"type": "offline"})
    s.event({"type": "subscriptions.updated"})
    drain(s)
    social_lifecycle.reconcile(db, due)
    assert db.execute("SELECT count(*) FROM social_inputs WHERE valid=1").fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM social_windows").fetchone()[0] == 1
    assert not db.execute("SELECT 1 FROM social_effects").fetchone()


def test_known_ws_edit_requires_direct_read_even_when_stale_head_contains_id(watcher):
    t = watcher
    t.api.missing = True
    t.s.event({"type": "message.upserted", "chatID": KEY[1], "ids": ["historical"]})
    assert not t.fresh()
    drain(t.s)
    assert not t.fresh() and t.db.execute("SELECT direct FROM social_poll_pending").fetchone()[0]
    t.api.missing = False
    t.api.items[0].update(text="修改", editedTimestamp="2031-01-02T10:00:04+08:00")
    t.now[0] += 30
    drain(t.s)
    assert "historical" in t.api.calls and t.fresh()
    assert not t.db.execute("SELECT 1 FROM social_poll_pending").fetchone()


def test_deadline_rechecks_account_status_before_catalog_refresh(watcher):
    t = watcher
    with t.db:
        t.db.execute("INSERT INTO social_windows VALUES(?,?,'open',?)", (*KEY, t.clock() + 5000))
    t.api.accounts = lambda: [{"accountID": "a", "network": "WeChat", "status": "disconnected"}]
    t.now[0] += 5
    assert t.s.step()
    assert not t.fresh() and len(t.pages) == 1


def test_matrix_event_alias_replay_edit_and_scoped_delete(watcher):
    t = watcher
    event_id, mid = "$fixture:example.org", "34567"
    calls = []
    canonical = message(mid, "晚点聊", 1)
    t.now[0] += 2
    t.api.items.insert(0, canonical.copy())

    def lookup_event(chat_id, raw_id):
        assert (chat_id, raw_id) == (KEY[1], event_id)
        calls.append(raw_id)
        return canonical.copy()

    t.api.lookup_event = lookup_event
    frame = {"type": "message.upserted", "chatID": KEY[1], "ids": [event_id]}
    for _ in range(2):
        t.s.event(frame)
        assert not t.fresh()
        drain(t.s)
        assert t.fresh() and not t.db.execute("SELECT 1 FROM social_poll_pending").fetchone()
        assert tuple(
            t.db.execute("""SELECT account_id,chat_id,event_id,message_id
            FROM social_poll_aliases""").fetchone()
        ) == (*KEY, event_id, mid)
        assert (
            t.db.execute("SELECT count(*) FROM messages WHERE id IN (?,?)", (event_id, mid)).fetchone()[
                0
            ]
            == 1
        )
        assert t.ids() == {mid}
    assert calls
    # The event lookup sees the edit before the cached first page does.
    canonical.update(text="改到八点", editedTimestamp="2031-01-02T10:00:02+08:00")
    t.s.event(frame)
    drain(t.s)
    assert t.db.execute("SELECT text FROM messages WHERE id=?", (mid,)).fetchone()[0] == "改到八点"
    assert t.fresh() and not t.db.execute("SELECT 1 FROM social_poll_pending").fetchone()
    # Reuse both identifiers in a different DM and a different account.
    with t.db:
        t.db.execute("INSERT INTO accounts(account_id,network) VALUES('b','WeChat')")
        for key in (("a", "other"), ("b", "chat")):
            t.db.execute("INSERT INTO chats(account_id,id,kind) VALUES(?,?,'single')", key)
            t.db.execute(
                """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,text)
                VALUES(?,?,?,1,?,'保留')""",
                (*key, mid, canonical["timestamp"]),
            )
            t.db.execute("INSERT INTO social_polls(account_id,chat_id) VALUES(?,?)", key)
            t.db.execute(
                """INSERT INTO social_poll_aliases(account_id,chat_id,event_id,message_id)
                VALUES(?,?,?,?)""",
                (*key, event_id, mid),
            )
    t.s.event({**frame, "type": "message.deleted"})
    drain(t.s)
    assert list(
        map(
            tuple,
            t.db.execute(
                """SELECT account_id,chat_id,deleted,text
        FROM messages WHERE id=? ORDER BY account_id,chat_id""",
                (mid,),
            ),
        )
    ) == [(*KEY, 1, None), ("a", "other", 0, "保留"), ("b", "chat", 0, "保留")]
    assert t.fresh() and not t.db.execute("SELECT 1 FROM social_poll_pending").fetchone()
