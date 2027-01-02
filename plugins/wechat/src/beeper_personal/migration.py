"""Transactional archive initialization, explicit offline V1 import and restore checks."""

import sqlite3
from contextlib import closing
from pathlib import Path

from .archive_schema import (
    EXTENSIONS,
    MESSAGES,
    RESOLVED_SUBSCRIPTIONS,
    SCHEMA,
    TAG_GUARDS,
    TRIAGE_GROUPS,
    VERSION,
)

BUSINESS_TABLES = (
    "message_work",
    "people",
    "identities",
    "tags",
    "person_tags",
    "event_defs",
    "actions",
    "event_actions",
    "tag_subscriptions",
    "person_subscriptions",
    "episodes",
    "episode_messages",
    "followups",
    "followup_messages",
    "followup_history",
    "timer_jobs",
    "business_events",
    "action_runs",
    "action_sources",
    "reminder_links",
    "legacy_hook_receipts",
)
_BASE = {"meta", "accounts", "chats", "cursors", "messages"}
_COLUMNS = (
    "account_id",
    "chat_id",
    "id",
    "ts",
    "timestamp",
    "sender_id",
    "sender_name",
    "is_sender",
    "kind",
    "text",
    "attachments",
    "edited_at",
    "deleted",
)
_REQUIRED = _BASE.union(
    BUSINESS_TABLES,
    {
        "visible_text",
        "message_fts",
        "fts_insert",
        "fts_update",
        "fts_delete",
        "sender_timeline",
        "resolved_subscriptions",
        "effective_subscriptions",
        "eligible_timers",
        "schedule_new",
        "schedule_change",
        "one_pending_reply",
        "check_episode_source",
        "check_item_source",
    },
)
_TAG_GUARDS = {"guard_person_tag_insert", "guard_person_tag_update"}


def _schema(db, text):
    # executescript implicitly commits an existing transaction in sqlite3's legacy transaction mode.
    statement = ""
    for line in text.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if statement.strip():
        raise RuntimeError("Incomplete archive schema")


def _version(db):
    return db.execute("PRAGMA user_version").fetchone()[0]


def _empty(db):
    return (
        _version(db) == 0
        and not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
    )


def _require_current(db):
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
    if _version(db) != VERSION or not _REQUIRED.issubset(names):
        raise RuntimeError("Archive needs explicit offline migration or repair")
    # A restored V2 may still have the legacy index. Never accept a partially upgraded schema.
    old = "one_primary_tag" in names
    if names & _TAG_GUARDS != (set() if old else _TAG_GUARDS):
        raise RuntimeError("Archive relationship guards need repair")
    return old


def _check_strangers(db):
    if db.execute("""
        SELECT 1 FROM person_tags s JOIN person_tags t USING(person_id)
        WHERE s.tag_id='stranger' AND t.tag_id NOT IN ('stranger','silent') LIMIT 1
    """).fetchone():
        raise RuntimeError("陌生人与其他关系标签冲突，请先复核联系人分组后重试")


def _ensure_equal_tags(db):
    if not _require_current(db):
        return
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        if not _require_current(db):  # Another worker upgraded while we waited for the lock.
            return
    _check_strangers(db)
    db.execute("DROP INDEX one_primary_tag")
    db.execute("UPDATE person_tags SET is_primary=0 WHERE is_primary<>0")
    db.execute("DROP VIEW resolved_subscriptions")
    _schema(db, TAG_GUARDS + RESOLVED_SUBSCRIPTIONS)


def _create(db):
    _schema(db, SCHEMA)
    db.execute(f"PRAGMA user_version={VERSION}")


def _ensure_groups(db):
    """Add missing V2 group definitions only. Never rename a tag or change any assignments."""
    groups = {**TRIAGE_GROUPS, "friend": "一般朋友", "close_friend": "特别好友", "leader": "领导"}
    tags = dict(db.execute("SELECT tag_id,name FROM tags"))
    if groups.items() <= tags.items():
        return
    db.executemany(
        "INSERT INTO tags(tag_id,name) VALUES(?,?) ON CONFLICT DO NOTHING",
        groups.items(),
    )
    tags = dict(db.execute("SELECT tag_id,name FROM tags"))
    if not groups.items() <= tags.items():
        raise RuntimeError("An existing tag conflicts with a social group")


def _ensure_plan(db):
    row = db.execute("SELECT handler,params_json FROM actions WHERE action_id='task.plan'").fetchone()
    if row:
        if tuple(row) != ("open_plan", "{}"):
            raise RuntimeError("Existing task.plan definition conflicts with local planning")
        # A user may have deliberately removed the association.
        return
    db.execute("INSERT OR IGNORE INTO actions VALUES('task.plan','open_plan','{}')")
    db.execute("""INSERT OR IGNORE INTO event_actions SELECT event_id,'task.plan'
        FROM event_defs WHERE event_id='plan_confirm'""")


def ensure_received_mode(db):
    """Existing queued messages have no evidence of planning permission at receipt."""
    for table in ("message_work", "social_triage"):
        query = f"PRAGMA table_info({table})"
        columns = {r[1] for r in db.execute(query)}
        if columns and "received_mode" not in columns:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if "received_mode" not in {r[1] for r in db.execute(query)}:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN received_mode TEXT NOT NULL DEFAULT 'notify_only'"
                )


def initialize(db):
    """Open a current archive or create a new one. Never rebuild existing user data here."""
    if _empty(db):
        with db:
            db.execute("BEGIN IMMEDIATE")
            if _empty(db):  # Another new worker might have initialized it while we waited.
                _create(db)
    with db:
        _ensure_equal_tags(db)
        _ensure_groups(db)
        _ensure_plan(db)
        ensure_received_mode(db)


def business_counts(db):
    tables = BUSINESS_TABLES
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_triage'").fetchone():
        tables += ("social_triage",)
    return {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in tables}


def verify(db):
    """Deep check on a writable connection. FTS5 rank=1 compares the index with its external content."""
    old = _require_current(db)
    _check_strangers(db)
    if not old and db.execute("SELECT 1 FROM person_tags WHERE is_primary<>0 LIMIT 1").fetchone():
        raise RuntimeError("Archive contains invalid relationship flags")
    if [r[0] for r in db.execute("PRAGMA integrity_check")] != ["ok"] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone() is not None:
        raise RuntimeError("Archive integrity or foreign key check failed")
    db.execute("SAVEPOINT verify_fts")
    try:
        db.execute("INSERT INTO message_fts(message_fts,rank) VALUES ('integrity-check',1)")
    finally:
        db.execute("RELEASE verify_fts")


def _upgrade(db):
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    columns = tuple(row[1] for row in db.execute("PRAGMA table_info(messages)"))
    if _version(db) not in (0, 1) or tables != _BASE or columns != _COLUMNS:
        raise RuntimeError("Unexpected archive layout, refusing to rebuild")
    before = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    db.execute("ALTER TABLE messages RENAME TO messages_v1")
    _schema(db, MESSAGES)
    fields = ",".join(_COLUMNS)
    db.execute(f"INSERT INTO messages(msg_pk,{fields}) SELECT rowid,{fields} FROM messages_v1")
    if db.execute("SELECT count(*) FROM messages").fetchone()[0] != before:
        raise RuntimeError("Archive message count changed during migration")
    db.execute("DROP TABLE messages_v1")
    _schema(db, EXTENSIONS)
    db.execute("INSERT INTO message_fts(message_fts) VALUES ('rebuild')")
    db.execute(f"PRAGMA user_version={VERSION}")


def _receipts(db):
    # Never replay an old action or turn a historic message into a live notification.
    db.execute("""
        INSERT INTO legacy_hook_receipts(account_id,chat_id,message_id,sender_id,message_at,
                                         triggered_at,result,msg_pk)
        SELECT r.account_id,r.chat_id,r.message_id,r.sender_id,r.message_at,r.triggered_at,r.result,m.msg_pk
        FROM legacy.hook_receipts r
        LEFT JOIN messages m ON m.account_id=r.account_id AND m.chat_id=r.chat_id AND m.id=r.message_id
        WHERE true
        ON CONFLICT(account_id,chat_id,message_id) DO UPDATE SET msg_pk=excluded.msg_pk
        WHERE legacy_hook_receipts.msg_pk IS NULL AND excluded.msg_pk IS NOT NULL
    """)


def migrate(path, legacy_path=None):
    """Run explicitly while the archive workers are stopped, after making an online SQLite backup."""
    with closing(sqlite3.connect(path, uri=True, timeout=30)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        if legacy_path is not None:
            source = Path(legacy_path).resolve().as_uri() + "?mode=ro"
            db.execute("ATTACH DATABASE ? AS legacy", (source,))
        with db:
            db.execute("BEGIN IMMEDIATE")
            if _empty(db):
                _create(db)
            elif _version(db) != VERSION:
                _upgrade(db)
            _ensure_equal_tags(db)
            _ensure_groups(db)
            _ensure_plan(db)
            ensure_received_mode(db)
            if legacy_path is not None:
                _receipts(db)
            verify(db)
            return {
                "version": VERSION,
                "messages": db.execute("SELECT count(*) FROM messages").fetchone()[0],
                "receipts": db.execute("SELECT count(*) FROM legacy_hook_receipts").fetchone()[0],
                "unlinked": db.execute(
                    "SELECT count(*) FROM legacy_hook_receipts WHERE msg_pk IS NULL"
                ).fetchone()[0],
            }
