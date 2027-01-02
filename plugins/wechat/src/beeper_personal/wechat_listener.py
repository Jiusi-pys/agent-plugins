"""The sole live subscription belongs to sync. Only verified private chat changes reach local rules."""

import logging
import sqlite3
from contextlib import contextmanager

from . import social_buffer, social_poll
from .archive import UPSERT, delivered, normalize, recent_cutoff
from .beeper import BeeperError
from .followup_rules import intake_mode

LOG = logging.getLogger(__name__)


@contextmanager
def transaction(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def _change(row):
    if row["deleted"]:
        return f"removed:{row['deleted']}"
    return "edit:" + row["edited_at"] if row["edited_at"] else "initial"


def _eligible(db, row):
    # A tombstone can lack timestamp, direction and sender. Only reconcile known sources.
    if row["deleted"] or row["edited_at"]:
        return (
            db.execute(
                "SELECT 1 FROM episode_messages WHERE msg_pk=? UNION ALL "
                "SELECT 1 FROM followup_messages WHERE msg_pk=? LIMIT 1",
                (row["msg_pk"],) * 2,
            ).fetchone()
            is not None
        )
    if row["is_sender"] is None:
        return False
    if not row["is_sender"]:
        return (
            db.execute(
                "SELECT 1 FROM identities WHERE account_id=? AND sender_id=? AND enabled_since_ms<=?",
                (row["account_id"], row["sender_id"], row["ts"]),
            ).fetchone()
            is not None
        )
    return (
        db.execute(
            """SELECT 1 FROM identities i JOIN messages m USING(account_id,sender_id)
        WHERE m.account_id=? AND m.chat_id=? AND m.deleted=0 AND m.is_sender=0
        AND i.enabled_since_ms<=? LIMIT 1""",
            (row["account_id"], row["chat_id"], row["ts"]),
        ).fetchone()
        is not None
    )


class WeChatInbox:
    """Archive's transaction records work. Re-read from Beeper outside the transaction."""

    def __init__(self, store):
        self.store, self.db = store, store.db
        self.notified = set()
        self.next_review = 0
        self.recheck = set()
        store.on_records = self.enqueue

    def notify(self, key, ids):
        if len(self.notified) > 4096:
            self.notified.clear()
        self.notified.update((*key, mid) for mid in ids if isinstance(mid, str))

    def enqueue(self, db, key, records):
        if not db.execute(
            """SELECT 1 FROM chats c JOIN accounts USING(account_id)
            WHERE c.account_id=? AND c.id=? AND network='WeChat' AND kind='single'
            AND EXISTS(SELECT 1 FROM identities WHERE account_id=c.account_id)""",
            key,
        ).fetchone():
            return
        now = self.store.now()
        social = social_poll.enabled(db)
        buffered = social and social_buffer.enabled(db)
        if social:
            from .social_lifecycle import capture

            db.executemany(
                """DELETE FROM social_poll_pending
                WHERE account_id=? AND chat_id=? AND message_id=? AND (direct=0 OR ?!=0)""",
                ((*data[:3], data[-1]) for data in records),
            )
        for data in records:
            row = db.execute(
                "SELECT * FROM messages WHERE account_id=? AND chat_id=? AND id=?", data[:3]
            ).fetchone()
            if not row or (row["ts"] < recent_cutoff(now) and not (row["deleted"] or row["edited_at"])):
                continue
            if social:
                # Same transaction as messages and catch-up cursor. The legacy task queue
                # may be waiting on a model or may not recognize this edit or withdrawal.
                capture(db, row, int(self.store.clock() * 1000))
                if (
                    buffered
                    and not (row["deleted"] or row["edited_at"])
                    and not social_buffer.can_analyze(db, row["msg_pk"])
                ):
                    self.notified.discard(data[:3])
                    continue
            if not _eligible(db, row):
                continue
            # Freeze the maximum authority before another arrival can block this chat.
            mode = "excluded"
            if row["is_sender"] == 0 and not row["deleted"] and not row["edited_at"]:
                who = db.execute(
                    "SELECT person_id FROM identities WHERE account_id=? AND sender_id=?",
                    (row["account_id"], row["sender_id"]),
                ).fetchone()
                if who:
                    mode = intake_mode(db, who[0])
            elif row["is_sender"] == 1 and not row["deleted"] and not row["edited_at"]:
                # A delayed outgoing commitment cannot upgrade a proposal on promotion.
                peers = db.execute(
                    """SELECT DISTINCT i.person_id FROM messages m
                    JOIN identities i USING(account_id,sender_id)
                    WHERE m.account_id=? AND m.chat_id=? AND m.is_sender=0 AND m.deleted=0
                    AND i.enabled_since_ms<=? LIMIT 2""",
                    (row["account_id"], row["chat_id"], row["ts"]),
                ).fetchall()
                if len(peers) == 1:
                    mode = intake_mode(db, peers[0][0])
            db.execute(
                """INSERT INTO message_work(msg_pk,change_key,source,enqueued_ms,received_mode)
                VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (
                    row["msg_pk"],
                    _change(row),
                    "live" if data[:3] in self.notified else "catchup",
                    now * 1000,
                    mode,
                ),
            )
            self.notified.discard(data[:3])

    def process_one(self, api, now):
        from .followups import process_message
        from .social_triage import defer

        row = self.db.execute(
            """SELECT m.*, w.change_key FROM message_work w JOIN messages m USING(msg_pk)
            JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id JOIN accounts a
            ON a.account_id=c.account_id WHERE w.state='ready' AND coalesce(w.lease_until_ms,0)<=?
            AND c.catchup IS NULL AND c.active=1 AND c.kind='single' AND a.network='WeChat'
            AND a.error IS NULL AND c.error IS NULL
            AND NOT EXISTS (SELECT 1 FROM message_work earlier JOIN messages prev USING(msg_pk)
              WHERE earlier.state='claimed' AND prev.account_id=m.account_id AND prev.chat_id=m.chat_id)
            ORDER BY m.ts,m.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return False
        ident = (row["msg_pk"], row["change_key"])
        try:
            record = None
            if not row["deleted"] and not social_buffer.enabled(self.db):
                chat = api.get_chat(row["chat_id"])
                if (chat.get("network"), chat.get("accountID"), chat.get("type")) != (
                    "WeChat",
                    row["account_id"],
                    "single",
                ):
                    raise BeeperError("Chat scope changed")
                record = api.lookup(row["chat_id"], row["id"])
                if record is None or record.get("id") != row["id"] or not delivered(record):
                    raise BeeperError("Message unavailable")
                record = normalize(row["account_id"], row["chat_id"], record)
            with transaction(self.db):
                if record:
                    self.db.execute(UPSERT, record)
                current = self.db.execute("SELECT * FROM messages WHERE msg_pk=?", ident[:1]).fetchone()
                if _eligible(self.db, current) and (
                    ident[1] != "initial"
                    or not social_buffer.enabled(self.db)
                    or social_buffer.can_analyze(self.db, row["msg_pk"])
                ):
                    if ident[1] == "initial" and defer(self.db, current, now):
                        return True
                    process_message(self.db, row["msg_pk"], now)
                self.db.execute(
                    "UPDATE message_work SET state='done',lease_until_ms=NULL WHERE msg_pk=? AND change_key=?",
                    ident,
                )
        except (BeeperError, ValueError, sqlite3.IntegrityError) as exc:
            # A temporary error must not advance the work cursor or silently lose this event.
            LOG.warning("WeChat follow-up deferred (%s)", type(exc).__name__)
            with self.db:
                self.db.execute(
                    "UPDATE message_work SET lease_until_ms=? WHERE msg_pk=? AND change_key=?",
                    (now + 30000, *ident),
                )
        return True

    def advance(self, sync):
        """Wait for chronological catch-up. Before simulating reminders force one fresh head pass."""
        from .followups import tick

        now = self.store.now()
        if sync.ws != "online" or sync.force_heads:
            return False
        if self.process_one(sync.api, now * 1000):
            return True
        if now < self.next_review:
            return False
        if self.recheck:
            waiting = {k for k in self.recheck if k in sync.front and k not in sync.retries}
            if waiting:
                return False
            candidates = self.recheck.difference(sync.retries)
            self.recheck.clear()
            self.next_review = now + 20
            with transaction(self.db):
                if self.db.execute("SELECT 1 FROM meta WHERE key='last_error' AND value!=''").fetchone():
                    return False
                fresh = {
                    key
                    for key in candidates
                    if self.db.execute(
                        """SELECT 1 FROM chats c JOIN accounts a USING(account_id)
                    WHERE c.account_id=? AND c.id=? AND a.network='WeChat' AND a.error IS NULL
                      AND c.active=1 AND c.error IS NULL AND c.kind='single' AND c.catchup IS NULL
                      AND c.last_sync>=? AND NOT EXISTS(
                       SELECT 1 FROM message_work w JOIN messages m USING(msg_pk)
                       WHERE w.state!='done' AND m.chat_id=c.id AND m.account_id=c.account_id)""",
                        (*key, now - 90),
                    ).fetchone()
                }
                if fresh:
                    tick(self.db, now * 1000, verified_chats=fresh)
            return True
        self.recheck = {
            tuple(r)
            for r in self.db.execute(
                """SELECT DISTINCT account_id,chat_id FROM eligible_timers JOIN followups USING(followup_id)
            WHERE run_at_ms<=?
            UNION SELECT account_id,chat_id FROM timer_jobs j JOIN followups f USING(followup_id,revision)
            WHERE j.state='claimed' AND j.lease_until_ms<=?""",
                (now * 1000, now * 1000),
            )
            if tuple(r) in sync.keys.get(r[1], ())
        }
        for key in self.recheck:
            sync.front[key] = None
        if not self.recheck:
            self.next_review = now + 15
        return False
