"""Adaptive private-chat reconciliation by the existing archive reader.

Only an uninterrupted head read that starts after the deadline counts. Do not
reuse chats.last_sync: history scans and continuation pages also update it.
"""

import time

from . import legacy_scheduler as schedule
from . import social_buffer

INTERVAL = schedule.INTERVALS[2]
MAX_AGE_MS = 45_000


def ensure(db):
    """Caller owns the transaction. A legacy archive stays passive until opt-in."""
    db.execute("""CREATE TABLE IF NOT EXISTS social_polls(
        account_id TEXT NOT NULL, chat_id TEXT NOT NULL, checked_ms INTEGER, attempt_ms INTEGER,
        PRIMARY KEY(account_id,chat_id),
        FOREIGN KEY(account_id,chat_id) REFERENCES chats(account_id,id)) WITHOUT ROWID""")
    # A WebSocket hint can precede HTTP visibility or refer to an edit outside the first page.
    db.execute("""CREATE TABLE IF NOT EXISTS social_poll_pending(
        account_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
        direct INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account_id,chat_id,message_id),
        FOREIGN KEY(account_id,chat_id) REFERENCES social_polls ON DELETE CASCADE) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_poll_aliases(
        account_id TEXT NOT NULL, chat_id TEXT NOT NULL, event_id TEXT NOT NULL, message_id TEXT NOT NULL,
        PRIMARY KEY(account_id,chat_id,event_id),
        FOREIGN KEY(account_id,chat_id,message_id) REFERENCES messages(account_id,chat_id,id)) WITHOUT ROWID""")
    db.execute("""CREATE INDEX IF NOT EXISTS social_poll_peers
        ON messages(account_id,sender_id,chat_id) WHERE deleted=0 AND is_sender=0""")

    schedule.ensure(db)


def _has(db, name):
    return (
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def enabled(db):
    return _has(db, "social_polls")


def _online(db, now_ms):
    return bool(
        db.execute(
            """SELECT 1 WHERE (SELECT value FROM meta WHERE key='ws')='online'
        AND (SELECT CAST(value AS INTEGER) FROM meta WHERE key='heartbeat') BETWEEN ? AND ?
        AND NOT EXISTS(SELECT 1 FROM meta WHERE key='last_error' AND value!='')""",
            (now_ms // 1000 - 25, now_ms // 1000),
        ).fetchone()
    )


_VERIFIED = """FROM social_polls p
    JOIN chats c ON c.account_id=p.account_id AND c.id=p.chat_id
    JOIN accounts a ON a.account_id=p.account_id
    WHERE a.network='WeChat' AND c.kind='single' AND c.active=1
    AND a.error IS NULL AND c.error IS NULL AND c.catchup IS NULL
    AND p.checked_ms BETWEEN ? AND ?
    AND NOT EXISTS(SELECT 1 FROM social_poll_pending h
        WHERE h.account_id=p.account_id AND h.chat_id=p.chat_id)"""


def request(db, account, chat, now):
    # A single verification slot per chat. Business checks never invoke HTTP themselves.
    if not social_buffer.enabled(db) or not _online(db, now):
        return
    key = (account, chat)
    if db.execute(
        """SELECT 1 FROM social_schedule WHERE account_id=? AND chat_id=?
        AND queued_ms IS NULL AND started_ms IS NULL AND coalesce(retry_ms,0)<=?
        AND NOT EXISTS (SELECT 1 FROM social_polls WHERE account_id=? AND chat_id=? AND attempt_ms>?)""",
        (*key, now, *key, now - 5000),
    ).fetchone():
        schedule.enqueue(db, key, now, "Apple 执行前核验")


def fresh(db, account_id, chat_id, since_ms, now_ms):
    if not enabled(db) or not _online(db, now_ms):
        return False
    if (
        social_buffer.enabled(db)
        and db.execute(
            "SELECT 1 FROM social_ingress WHERE account_id=? AND chat_id=?", (account_id, chat_id)
        ).fetchone()
    ):
        return False
    return bool(
        db.execute(
            "SELECT 1 " + _VERIFIED + " AND p.account_id=? AND p.chat_id=?",
            (max(since_ms, now_ms - MAX_AGE_MS), now_ms, account_id, chat_id),
        ).fetchone()
    )


def stats(db, now_ms=None):
    """Count local checks separately from the remote freshness certificates."""
    from . import social_scheduler

    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    active = enabled(db)
    online = active and _online(db, now_ms)
    local = social_scheduler.enabled(db)
    verify_scope = (
        """ AND EXISTS (SELECT 1 FROM social_db_schedule q
        WHERE q.account_id=p.account_id AND q.chat_id=p.chat_id)"""
        if local
        else ""
    )
    if local and social_buffer.enabled(db):
        verify_scope += """ AND NOT EXISTS (SELECT 1 FROM social_ingress h
            WHERE h.account_id=p.account_id AND h.chat_id=p.chat_id)"""
    verified = (
        db.execute(
            "SELECT count(*) " + _VERIFIED + verify_scope, (now_ms - MAX_AGE_MS, now_ms)
        ).fetchone()[0]
        if online
        else 0
    )
    extra = {}
    if local:
        tracked, checked = db.execute(
            "SELECT count(*),max(last_checked_ms) FROM social_db_schedule"
        ).fetchone()
        queued, overdue = social_scheduler.backlog(db, now_ms)
        extra = {
            "strategy": "database",
            "source": "sqlite",
            "queued": queued,
            "overdue": overdue,
            "last_verified_ms": db.execute("SELECT max(checked_ms) FROM social_polls").fetchone()[0],
        }
    elif active:
        tracked, checked = db.execute("SELECT count(*),max(checked_ms) FROM social_polls").fetchone()
        if _has(db, "social_schedule"):
            queued, overdue = schedule.backlog(db, now_ms)
            extra = {"strategy": "adaptive", "queued": queued, "overdue": overdue}
    else:
        tracked, checked = 0, None
    return {
        **extra,
        "interval_seconds": None if local else INTERVAL,
        "enabled": active,
        "online": online,
        "tracked": tracked,
        "verified": verified,
        "last_checked_ms": checked,
    }


class Poll(schedule.Dispatch):
    """Share the reader, account checks and pagination machinery with the archive."""

    def tick(self, now):
        if social_buffer.enabled(self.db):
            from .social_transport import tick

            return tick(self, now)
        return super().tick(now)

    def invalidate(self, key, ids=(), *, now_ms):
        if enabled(self.db):
            with self.db:
                self.db.execute(
                    "UPDATE social_polls SET checked_ms=NULL WHERE account_id=? AND chat_id=?", key
                )
                self.wake(key, now_ms, "实时消息")
                self.db.executemany(
                    """INSERT OR IGNORE INTO social_poll_pending
                    SELECT account_id,chat_id,?,EXISTS(SELECT 1 FROM messages
                        WHERE account_id=? AND chat_id=? AND id=? AND deleted!=1)
                    FROM social_polls WHERE account_id=? AND chat_id=?""",
                    [(mid, *key, mid, *key) for mid in ids if isinstance(mid, str) and mid],
                )

    def next_key(self, sync, now):
        if not enabled(self.db):
            return None
        self.tick(now * 1000)
        # Unknown/disconnected chats may not be in the current account catalog.
        # Leave the rest of the queue runnable even while one account is unavailable.
        for _ in range(32):
            key = self.pick(now * 1000)
            if key is None:
                return None
            due = sync.retries.get(key, (0,))[0]
            if key in sync.keys.get(key[1], ()) and due <= now:
                return key
            target = max(due, now + 5) * 1000
            with self.db:
                self.db.execute(
                    """UPDATE social_schedule SET queued_ms=NULL,
                  next_poll_ms=?,retry_ms=? WHERE account_id=? AND chat_id=?""",
                    (target, target, *key),
                )
        return None

    def start(self, key, now, started_ms=None):
        if not enabled(self.db) or key not in self.managed:
            return False
        with self.db:
            self.begin(key, started_ms if started_ms is not None else now * 1000)
            return (
                self.db.execute(
                    """UPDATE social_polls SET checked_ms=NULL,attempt_ms=?
                WHERE account_id=? AND chat_id=?""",
                    (now * 1000, *key),
                ).rowcount
                > 0
            )

    def verify_deadline(self, api, key, now):
        """The websocket may still be up while a single bridge has disconnected."""
        if (
            not _has(self.db, "social_windows")
            or not self.db.execute(
                """SELECT 1 FROM social_windows WHERE state='open' AND account_id=?
            AND chat_id=? AND due_ms<=?""",
                (*key, now * 1000),
            ).fetchone()
        ):
            return True
        chat = api.get_chat(key[1])
        return (chat.get("accountID"), chat.get("id"), chat.get("network"), chat.get("type")) == (
            *key,
            "WeChat",
            "single",
        ) and any(
            a.get("accountID") == key[0]
            and a.get("network") == "WeChat"
            and a.get("status", "connected") == "connected"
            for a in api.accounts()
        )

    def canonical(self, key, mid):
        if (
            not isinstance(mid, str)
            or not mid.startswith("$")
            or not _has(self.db, "social_poll_aliases")
        ):
            return mid
        match = self.db.execute(
            """SELECT message_id FROM social_poll_aliases
            WHERE account_id=? AND chat_id=? AND event_id=?""",
            (*key, mid),
        ).fetchone()
        return match[0] if match else mid

    def remember(self, key, mid, canonical):
        if mid == canonical or not _has(self.db, "social_poll_aliases"):
            return
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO social_poll_aliases
                SELECT account_id,chat_id,?,? FROM social_polls WHERE account_id=? AND chat_id=?""",
                (mid, canonical, *key),
            )

    def resolved(self, key, mid, *, version=None):
        if not enabled(self.db):
            return False
        with self.db:
            if social_buffer.enabled(self.db):
                if not self.db.in_transaction:
                    self.db.execute("BEGIN IMMEDIATE")
                if (
                    version is not None
                    and self.db.execute(
                        "SELECT 1 FROM social_ingress WHERE account_id=? AND chat_id=? AND message_id=? AND changed_ms!=?",
                        (*key, mid, version),
                    ).fetchone()
                ):
                    return False
                self.db.execute(
                    "DELETE FROM social_ingress WHERE account_id=? AND chat_id=? AND message_id=?",
                    (*key, mid),
                )
            self.db.execute(
                """DELETE FROM social_poll_pending
                WHERE account_id=? AND chat_id=? AND message_id=?""",
                (*key, mid),
            )
        return bool(
            self.db.execute(
                """SELECT 1 FROM social_polls p
            WHERE p.account_id=? AND p.chat_id=? AND NOT EXISTS(
            SELECT 1 FROM social_poll_pending h WHERE h.account_id=p.account_id AND h.chat_id=p.chat_id)""",
                key,
            ).fetchone()
        )

    def finish(self, sync, key):
        pending = self.db.execute(
            """SELECT message_id FROM social_poll_pending
            WHERE account_id=? AND chat_id=? LIMIT 32""",
            key,
        ).fetchall()
        if pending:
            for (mid,) in pending:
                sync.edits[(key, mid)] = None
            return "partial"
        if sync.ws != "online" or sync.force_heads or not _online(self.db, sync.store.now() * 1000):
            return "offline"
        with self.db:
            updated = self.db.execute(
                """UPDATE social_polls SET checked_ms=attempt_ms
                WHERE account_id=? AND chat_id=?
                AND EXISTS (SELECT 1 FROM accounts WHERE account_id=? AND error IS NULL)
                AND EXISTS (SELECT 1 FROM social_schedule WHERE account_id=? AND chat_id=? AND interrupted=0)""",
                (*key, key[0], *key),
            )
        return "ok" if updated.rowcount else "offline"


def scheduler(db, person_id=None, *, private=False, now_ms=None):
    from . import social_scheduler

    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    backend = social_scheduler if social_scheduler.enabled(db) else schedule
    return backend.summary(db, person_id, private, now, stats(db, now))
