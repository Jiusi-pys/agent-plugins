"""Synthetic pre-upgrade archives and isolated restore checks."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from mcp.server.fastmcp import FastMCP

from beeper_personal.archive import Archive
from beeper_personal.archive_jobs import readonly, snapshot
from beeper_personal.archive_schema import BASE
from beeper_personal.archive_tools import register
from beeper_personal.followup_rules import triage_excluded
from beeper_personal.migration import initialize, migrate, verify

V1 = """
CREATE TABLE messages(
 account_id TEXT NOT NULL,chat_id TEXT NOT NULL,id TEXT NOT NULL,ts INTEGER NOT NULL,
 timestamp TEXT NOT NULL,sender_id TEXT,sender_name TEXT,is_sender INTEGER,kind TEXT,
 text TEXT, attachments TEXT NOT NULL DEFAULT '[]',edited_at TEXT,deleted INTEGER DEFAULT 0,
 PRIMARY KEY(account_id,chat_id,id), FOREIGN KEY(account_id,chat_id) REFERENCES chats(account_id,id));
CREATE INDEX chat_timeline ON messages(account_id,chat_id,ts DESC,id DESC);
CREATE INDEX account_timeline ON messages(account_id,ts DESC,id DESC,chat_id DESC);
"""

KEY = ("wx", "dm")
STAMP = "2027-01-01T10:00:00+08:00"


def seed(db):
    db.execute("INSERT INTO accounts(account_id,network) VALUES('wx','WeChat')")
    db.execute(
        "INSERT INTO chats(account_id,id,kind,backfilled,last_deep) VALUES('wx','dm','single',1,2)"
    )


def message(mid, **fields):
    return {
        "accountID": "wx",
        "chatID": "dm",
        "senderID": "synthetic",
        "id": mid,
        "timestamp": STAMP,
        "text": "课程作业",
        **fields,
    }


def tool(path, name, allowed=None, **kwargs):
    mcp = FastMCP()
    register(mcp, path, {"WeChat"} if allowed is None else allowed)
    return asyncio.run(mcp.call_tool(name, kwargs))[1]


@pytest.fixture
def old(tmp_path):
    path, legacy = tmp_path / "archive.sqlite3", tmp_path / "legacy #1.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(BASE + V1)
        seed(db)
        db.execute("INSERT INTO cursors VALUES('wx','dm','head','page-2')")
        db.execute("UPDATE chats SET catchup='page-2'")
        db.execute("INSERT INTO meta VALUES('heartbeat','1234')")
        db.execute(
            """INSERT INTO messages(rowid,account_id,chat_id,id,ts,timestamp,text)
                    VALUES(23,'wx','dm','m1',1234,?,'课程作业')""",
            (STAMP,),
        )
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute("""CREATE TABLE hook_receipts(account_id,chat_id,message_id,sender_id,
                      message_at,triggered_at,result)""")
        db.executemany(
            "INSERT INTO hook_receipts VALUES('wx','dm',?,'synthetic',?,?,'logged')",
            [(mid, STAMP, STAMP) for mid in ("m1", "unlinked")],
        )
    return path, legacy


def test_upgrade_explicit_reentrant_no_replay(old):
    path, legacy = old
    with pytest.raises(RuntimeError, match="offline migration"):
        Archive(path)
    initial = legacy.read_bytes()
    assert (
        migrate(path, legacy)
        == migrate(path, legacy)
        == {
            "version": 2,
            "messages": 1,
            "receipts": 2,
            "unlinked": 1,
        }
    )
    assert initial == legacy.read_bytes()
    with closing(Archive(path)) as store:
        q = store.db.execute
        assert dict(q("SELECT tag_id,name FROM tags WHERE tag_id IN ('merchant','stranger')")) == {
            "merchant": "商家",
            "stranger": "陌生人",
        }
        assert q("SELECT value FROM meta WHERE key='heartbeat'").fetchone()[0] == "1234"
        assert q("SELECT cursor FROM cursors").fetchone()[0] == store.chat(KEY)["catchup"] == "page-2"
        assert q("SELECT rowid FROM message_fts WHERE message_fts MATCH '课程作业'").fetchone()[0] == 23
        assert dict(q("SELECT message_id,msg_pk FROM legacy_hook_receipts")) == {
            "m1": 23,
            "unlinked": None,
        }
        for name in ("message_work", "business_events", "action_runs", "followups", "timer_jobs"):
            assert not q(f"SELECT 1 FROM {name}").fetchone()
        store.upsert(KEY, [message("m1"), message("unlinked")])
        assert q("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert q("SELECT msg_pk FROM messages WHERE id='m1'").fetchone()[0] == 23
        verify(store.db)
    assert migrate(path, legacy)["unlinked"] == 0


@pytest.mark.parametrize("offline", [False, True])
def test_add_groups_to_current_archive_without_reclassifying_contacts(tmp_path, offline):
    path = tmp_path / "v2.sqlite3"
    with closing(Archive(path)) as store:
        store.db.executescript("""
            DELETE FROM tags WHERE tag_id IN ('merchant','stranger');
            INSERT INTO people(person_id,alias) VALUES ('p','demo');
            INSERT INTO person_tags VALUES ('p','family',0),('p','silent',0);
            INSERT INTO person_subscriptions VALUES ('p','material_request',1,300000);
            """)
    if offline:
        assert migrate(path)["version"] == 2
        with closing(readonly(path)) as db:
            assert db.execute(
                "SELECT count(*) FROM tags WHERE tag_id IN ('merchant','stranger')"
            ).fetchone() == (2,)
    for _ in range(2):
        with closing(Archive(path)) as store:
            q = store.db.execute
            assert {
                t for (t,) in q("SELECT tag_id FROM tags WHERE tag_id IN ('merchant','stranger')")
            } == {"merchant", "stranger"}
            assert not q(
                "SELECT 1 FROM tag_subscriptions WHERE tag_id IN ('merchant','stranger')"
            ).fetchone()
            assert dict(q("SELECT tag_id,is_primary FROM person_tags WHERE person_id='p'")) == {
                "family": 0,
                "silent": 0,
            }
            assert (
                q("SELECT wait_ms FROM person_subscriptions WHERE person_id='p'").fetchone()[0] == 300000
            )
            assert not triage_excluded(store.db, "p")
            for group in ("merchant", "stranger"):
                q("UPDATE person_tags SET tag_id=? WHERE tag_id='family'", (group,))
                assert triage_excluded(store.db, "p")
                store.db.rollback()


def test_add_groups_refuses_to_replace_or_relabel_existing_user_tag(tmp_path):
    path = tmp_path / "conflict.sqlite3"
    with closing(Archive(path)) as store:
        store.db.executescript("""
            DELETE FROM tags WHERE tag_id IN ('merchant','stranger');
            INSERT INTO tags(tag_id,name) VALUES('custom','陌生人');
            INSERT INTO people(person_id,alias) VALUES ('p','demo');
            INSERT INTO person_tags VALUES ('p','custom',0);
            """)
    with pytest.raises(RuntimeError, match="conflicts"):
        Archive(path)
    with closing(readonly(path)) as db:
        assert db.execute("SELECT tag_id,name FROM tags WHERE name IN ('商家','陌生人')").fetchall() == [
            ("custom", "陌生人")
        ]
        assert db.execute("SELECT * FROM person_tags").fetchall() == [("p", "custom", 0)]


@pytest.fixture
def ranked(tmp_path):
    """The old three-column V2 layout, including a slow primary and a faster second tag."""
    path = tmp_path / "ranked.sqlite3"
    with closing(Archive(path)) as store:
        store.db.executescript("""
            DROP TRIGGER guard_person_tag_insert;
            DROP TRIGGER guard_person_tag_update;
            CREATE UNIQUE INDEX one_primary_tag ON person_tags(person_id) WHERE is_primary=1;
            DROP VIEW resolved_subscriptions;
            CREATE VIEW resolved_subscriptions AS
              SELECT person_id,event_id,max(CASE WHEN is_primary THEN wait_ms END) AS wait_ms,0 AS muted
              FROM person_tags JOIN tag_subscriptions USING(tag_id) GROUP BY person_id,event_id;
            INSERT INTO people(person_id,alias) VALUES('p','first'),('q','second');
            INSERT INTO person_tags VALUES ('p','classmate',1),('p','family',0),
                                           ('q','stranger',1),('q','silent',0);
            INSERT INTO person_subscriptions VALUES('p','material_request',1,300000);
            """)
        verify(store.db)
    return path


@pytest.mark.parametrize("offline", [False, True])
def test_ranked_upgrade_preserves_membership_and_merges_waits(ranked, offline):
    if offline:
        assert migrate(ranked)["version"] == 2
    else:
        with closing(Archive(ranked)):
            pass
    with closing(sqlite3.connect(ranked)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='one_primary_tag'").fetchone()
        assert db.execute("SELECT * FROM person_tags ORDER BY person_id,tag_id").fetchall() == [
            ("p", "classmate", 0),
            ("p", "family", 0),
            ("q", "silent", 0),
            ("q", "stranger", 0),
        ]
        waits = db.execute(
            "SELECT event_id,wait_ms FROM resolved_subscriptions WHERE person_id='p'"
        ).fetchall()
        assert len(waits) == len(dict(waits)) == 5
        assert dict(waits)["reply_needed"] == 3600000
        assert dict(waits)["material_request"] == 300000
        before = db.execute("PRAGMA schema_version").fetchone()
        initialize(db)
        assert db.execute("PRAGMA schema_version").fetchone() == before
        verify(db)


def test_concurrent_ranked_upgrade(ranked):
    ready = Barrier(4)

    def open_archive(_):
        with closing(sqlite3.connect(ranked)) as db:
            ready.wait(timeout=10)
            initialize(db)
            return db.execute("SELECT count(*),sum(is_primary) FROM person_tags").fetchone()

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert list(workers.map(open_archive, range(4))) == [(4, 0)] * 4


@pytest.mark.parametrize("offline", [False, True])
def test_ranked_upgrade_requires_review_of_stranger_conflicts(ranked, offline):
    with closing(sqlite3.connect(ranked)) as db, db:
        db.execute("INSERT INTO person_tags VALUES('q','course_team',0)")
        before = list(db.iterdump())
    with pytest.raises(RuntimeError, match="陌生人.*复核"):
        if offline:
            migrate(ranked)
        else:
            Archive(ranked)
    with closing(readonly(ranked)) as db:
        assert list(db.iterdump()) == before


def test_ranked_upgrade_failure_after_schema_changes_rolls_back(ranked, tmp_path):
    legacy = tmp_path / "missing-receipts.sqlite3"
    legacy.touch()
    with closing(readonly(ranked)) as db:
        before = list(db.iterdump())
    with pytest.raises(sqlite3.OperationalError, match="hook_receipts"):
        migrate(ranked, legacy)
    with closing(readonly(ranked)) as db:
        assert list(db.iterdump()) == before


def test_tag_guards_for_both_insert_orders_and_reassignment(tmp_path):
    with closing(Archive(tmp_path / "archive.sqlite3")) as store:
        db = store.db
        db.executescript("""
            INSERT INTO people(person_id,alias) VALUES('p','first'),('q','second');
            INSERT INTO person_tags VALUES ('p','family',0),('p','merchant',0),
                                           ('q','silent',0),('q','stranger',0);
            """)
        for sql in (
            "INSERT INTO person_tags VALUES('p','partner',1)",
            "UPDATE person_tags SET is_primary=1 WHERE tag_id='family'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="is_primary"):
                db.execute(sql)
        for sql in (
            "INSERT INTO person_tags VALUES('p','stranger',0)",
            "INSERT INTO person_tags VALUES('q','merchant',0)",
            "INSERT INTO person_tags VALUES('q','course_team',0)",
            "UPDATE person_tags SET tag_id='stranger' WHERE tag_id='merchant'",
            "UPDATE person_tags SET tag_id='classmate' WHERE tag_id='silent'",
            "UPDATE person_tags SET person_id='q' WHERE tag_id='family'",
            "UPDATE person_tags SET person_id='p' WHERE tag_id='stranger'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="stranger"):
                db.execute(sql)
        db.execute("UPDATE person_tags SET tag_id='family' WHERE tag_id='stranger'")
        db.execute("UPDATE person_tags SET tag_id='stranger' WHERE person_id='q' AND tag_id='family'")
        verify(db)


def test_wait_priority_nulls_zero_overrides_and_mute(tmp_path):
    with closing(Archive(tmp_path / "archive.sqlite3")) as store:
        db = store.db
        db.executescript("""
            INSERT INTO people(person_id,alias) VALUES('p','first');
            INSERT INTO person_tags VALUES ('p','shared_plans',0);
            """)

        def waits():
            return [
                tuple(r)
                for r in db.execute(
                    "SELECT wait_ms,muted FROM resolved_subscriptions WHERE event_id='plan_confirm'"
                )
            ]

        assert waits() == [(7200000, 0)]  # Only NULL waits, use the event default.
        db.execute("INSERT INTO person_tags VALUES ('p','family',0),('p','classmate',0)")
        assert waits() == [(3600000, 0)]
        db.execute("UPDATE tag_subscriptions SET wait_ms=0 WHERE tag_id='classmate'")
        assert waits() == [(0, 0)]
        db.execute("UPDATE people SET wait_ms=660000")
        assert waits() == [(660000, 0)]
        db.execute("INSERT INTO person_subscriptions VALUES('p','plan_confirm',1,0)")
        db.execute("INSERT INTO person_tags VALUES ('p','silent',0)")
        assert waits() == [(0, 1)]
        assert not db.execute("SELECT 1 FROM effective_subscriptions").fetchone()
        db.execute("UPDATE person_subscriptions SET enabled=0")
        assert not waits()


def test_upgrade_failure_rolls_back_schema_and_old_rows(old):
    path, legacy = old
    with closing(sqlite3.connect(legacy)) as db:
        db.execute("DROP TABLE hook_receipts")
    with pytest.raises(sqlite3.OperationalError):
        migrate(path, legacy)
    with closing(readonly(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT rowid,text FROM messages").fetchall() == [(23, "课程作业")]
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='people'").fetchone()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert migrate(path)["messages"] == 1


def test_index_short_terms_literal_queries_direction_and_edit(tmp_path):
    path = tmp_path / "archive.sqlite3"

    def hits(query, **filters):
        return tool(path, "search_archived_messages", account_id="wx", query=query, **filters)[
            "messages"
        ]

    with closing(Archive(path)) as store:
        seed(store.db)
        store.upsert(
            KEY,
            [
                message("1", text='课程作业 "OR" A_B 100%', isSender="unknown"),
                message("2", senderID="different", isSender=False),
                message("3", text="试验报告", isSender=True),
            ],
        )
        assert [m["id"] for m in hits("作业")] == ["2", "1"]
        assert [m["id"] for m in hits("课程作业", sender_id="synthetic")] == ["1"]
        assert hits('"OR"')[0]["isSender"] is None
        assert hits("100%")[0]["id"] == "1"
        assert hits("a_b")[0]["id"] == "1"
        assert hits("课程作业")[0]["isSender"] is False
        assert hits("试验报告")[0]["isSender"] is True
        assert hits('" OR text:*') == []
        store.upsert(
            KEY, [message("2", isHidden=True), message("3", editedTimestamp=STAMP, text="新的标题")]
        )
        store.delete(KEY, ["1"])
        assert not hits("课程作业") and not hits("试验报告")
        assert hits("新的标题")[0]["id"] == "3"
        with store.db:
            store.db.execute("DELETE FROM messages WHERE id='3'")
        assert not hits("新的标题")
        verify(store.db)


def test_record_callback_is_atomic_for_page_upsert_and_tombstones(tmp_path):
    class API:
        def message_page(self, chat_id, cursor):
            return [message("one")], "next"

    with closing(Archive(tmp_path / "archive.sqlite3")) as store:
        with store.db:
            seed(store.db)

        def callback(db, key, records):
            assert key == KEY and db.in_transaction
            assert db.execute("SELECT deleted FROM messages").fetchone()[0] == records[0][-1]
            db.execute("INSERT INTO meta VALUES('check','temporary')")
            raise RuntimeError("rollback")

        store.on_records = callback
        for op in (
            lambda: store.page(API(), KEY),
            lambda: store.upsert(KEY, [message("one")]),
            lambda: store.delete(KEY, ["one"]),
        ):
            with pytest.raises(RuntimeError, match="rollback"):
                op()
            assert store.chat(KEY)["catchup"] is None
            assert store.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
            assert store.db.execute("SELECT count(*) FROM meta").fetchone()[0] == 0
            verify(store.db)


def test_followup_scope_restore_and_fts_damage_never_published(tmp_path):
    path = tmp_path / "archive.sqlite3"
    with closing(Archive(path)) as store:
        db = store.db
        seed(db)
        store.upsert(KEY, [message("1")])
        with db:
            db.execute("INSERT INTO people(person_id,alias) VALUES('person','private alias')")
            db.execute(
                "INSERT INTO identities(account_id,sender_id,person_id) VALUES('wx','s','person')"
            )
            db.execute("INSERT INTO person_tags VALUES('person','family',0)")
            db.executemany(
                """INSERT INTO followups(account_id,chat_id,origin_key,person_id,event_id,
                                         kind,opened_ms,due_ms,stage)
                   VALUES('wx','dm',?,'person','reply_needed',?,1,2,?)""",
                [("f1", "reply", "active"), ("f2", "task", "proposal"), ("f3", "task", "review")],
            )
            db.execute(
                "INSERT INTO reminder_links(followup_id,sync_key,updated_ms) VALUES(1,'example',1)"
            )
        assert db.execute("SELECT count(*) FROM eligible_timers").fetchone()[0] == 1
        backup, _ = snapshot(path, {KEY})
        restored = tmp_path / "backups" / backup
        summary = tool(restored, "archive_status")["wechat_followups"]
        assert summary == {
            "mode": "local_simulation",
            "people": 1,
            "pending": 3,
            "reply": 1,
            "task": 2,
            "review": 2,
            "reminded": 1,
        }
        assert "wechat_followups" not in tool(restored, "archive_status", {"Telegram"})
        with db:
            db.execute("INSERT INTO message_fts(message_fts,rowid,text) VALUES('delete',1,'课程作业')")
        with pytest.raises(sqlite3.DatabaseError):
            verify(db)
        with pytest.raises(sqlite3.DatabaseError):
            snapshot(path, {KEY})
        assert list(restored.parent.iterdir()) == [restored]


def test_history_filters_use_current_tags_inbound_identity_and_half_open_dates(tmp_path):
    path = tmp_path / "archive.sqlite3"

    def hits(text="作业", **filters):
        result = tool(path, "search_archived_messages", account_id="wx", query=text, **filters)
        return [m["id"] for m in result["messages"]]

    with closing(Archive(path)) as store:
        db = store.db
        seed(db)
        db.execute("INSERT INTO chats(account_id,id,kind) VALUES('wx','group','group')")
        store.upsert(
            KEY,
            [
                message("1", isSender=False),
                message("2", isSender=True),
                message("3", isSender=False, senderID="unknown"),
                message("4", isSender=None),
            ],
        )
        store.upsert(("wx", "group"), [message("5", chatID="group", isSender=False)])
        ts = db.execute("SELECT ts FROM messages WHERE id='1'").fetchone()[0]
        with db:
            db.execute("INSERT INTO people(person_id,alias) VALUES('person','demo')")
            db.execute("INSERT INTO identities VALUES('wx','synthetic','person',?)", (ts + 1000,))
            db.execute("INSERT INTO person_tags VALUES('person','classmate',0)")
        assert hits("课程作业", tag="同学", start_ms=ts, end_ms=ts + 1) == ["1"]
        assert hits(tag="classmate", person_id="person") == ["1"]
        assert hits(person_id="person", end_ms=ts) == []
        assert hits(tag="同学", start_ms=ts + 1) == []
        assert hits(tag="伴侣") == []
        assert hits(tag="同学", sender_id="unknown") == []
        with db:
            db.execute("DELETE FROM person_tags")
        assert hits(tag="同学") == []
        assert not db.execute("SELECT 1 FROM followups").fetchone()
