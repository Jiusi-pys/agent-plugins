"""Thirty-second private-chat reconciliation by the existing archive reader.

Only an uninterrupted head read that starts after the deadline counts. Do not
reuse chats.last_sync: history scans and continuation pages also update it.
"""

import time
from collections import OrderedDict

from .followup_rules import TRIAGE_EXCLUSIONS

INTERVAL = 30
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


def fresh(db, account_id, chat_id, since_ms, now_ms):
    if not enabled(db) or not _online(db, now_ms):
        return False
    return bool(
        db.execute(
            "SELECT 1 " + _VERIFIED + " AND p.account_id=? AND p.chat_id=?",
            (max(since_ms, now_ms - MAX_AGE_MS), now_ms, account_id, chat_id),
        ).fetchone()
    )


def stats(db, now_ms=None):
    now_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    active = enabled(db)
    online = active and _online(db, now_ms)
    tracked, checked = (
        db.execute("SELECT count(*),max(checked_ms) FROM social_polls").fetchone()
        if active
        else (0, None)
    )
    verified = (
        db.execute("SELECT count(*) " + _VERIFIED, (now_ms - MAX_AGE_MS, now_ms)).fetchone()[0]
        if online
        else 0
    )
    return {
        "interval_seconds": INTERVAL,
        "enabled": active,
        "online": online,
        "tracked": tracked,
        "verified": verified,
        "last_checked_ms": checked,
    }


def _targets(db):
    # Start at the small identity table, not at every archived conversation.
    excluded = tuple(TRIAGE_EXCLUSIONS)
    return [
        tuple(row)
        for row in db.execute(
            f"""
        SELECT DISTINCT i.account_id,m.chat_id FROM identities i
        CROSS JOIN messages m INDEXED BY social_poll_peers
        JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
        JOIN accounts a ON a.account_id=m.account_id
        WHERE m.account_id=i.account_id AND m.sender_id=i.sender_id
        AND m.is_sender=0 AND m.deleted=0 AND c.active=1 AND c.kind='single'
        AND a.network='WeChat' AND NOT EXISTS(
          SELECT 1 FROM person_tags t WHERE t.person_id=i.person_id
          AND t.tag_id IN ({",".join("?" for _ in excluded)}))
        ORDER BY i.account_id,m.chat_id""",
            excluded,
        )
    ]


class Poll:
    """Scheduling only. All HTTP operations, retries and cursors still belong to Sync."""

    def __init__(self, db):
        self.db = db
        self.ready = OrderedDict()
        self.reset()

    def reset(self):
        self.ready.clear()
        self.next_cycle = self.next_check = 0
        if enabled(self.db):
            with self.db:
                self.db.execute("UPDATE social_polls SET checked_ms=NULL WHERE checked_ms IS NOT NULL")

    def invalidate(self, key, ids=()):
        if enabled(self.db):
            with self.db:
                self.db.execute(
                    "UPDATE social_polls SET checked_ms=NULL WHERE account_id=? AND chat_id=?", key
                )
                self.db.executemany(
                    """INSERT OR IGNORE INTO social_poll_pending
                    SELECT account_id,chat_id,?,EXISTS(SELECT 1 FROM messages
                        WHERE account_id=? AND chat_id=? AND id=? AND deleted!=1)
                    FROM social_polls WHERE account_id=? AND chat_id=?""",
                    [(mid, *key, mid, *key) for mid in ids if isinstance(mid, str) and mid],
                )

    def _cycle(self, now):
        targets = _targets(self.db)
        prior = set(map(tuple, self.db.execute("SELECT account_id,chat_id FROM social_polls")))
        removed = prior.difference(targets)
        with self.db:
            self.db.executemany("DELETE FROM social_polls WHERE account_id=? AND chat_id=?", removed)
            self.db.executemany(
                "INSERT OR IGNORE INTO social_polls(account_id,chat_id) VALUES(?,?)", targets
            )
        for key in removed:
            self.ready.pop(key, None)
        self.ready.update(dict.fromkeys(targets))
        # Pull monitored and unresolved conversations ahead of routine bound DMs.
        priority = []
        params = ()
        if _has(self.db, "social_grants"):
            priority.append("""SELECT account_id,chat_id FROM social_grants
                WHERE revoked_ms IS NULL AND expires_ms>?""")
            params = (now * 1000,)
        if _has(self.db, "social_windows"):
            priority.append("SELECT account_id,chat_id FROM social_windows WHERE state='open'")
        if _has(self.db, "social_events"):
            priority.append("""SELECT account_id,chat_id FROM social_events
                WHERE phase NOT IN ('declined','cancelled','completed','review','expired')""")
        if priority:
            sql = " UNION ".join(priority)
            for row in self.db.execute(sql, params):
                if tuple(row) in self.ready:
                    self.ready.move_to_end(tuple(row), last=False)
        self.next_cycle = now + INTERVAL

    def next_key(self, sync, now):
        if now >= self.next_check and enabled(self.db):
            if now >= self.next_cycle:
                self._cycle(now)
            if _has(self.db, "social_windows"):
                for row in self.db.execute(
                    """SELECT DISTINCT p.account_id,p.chat_id
                    FROM social_windows w JOIN social_polls p USING(account_id,chat_id)
                    WHERE w.state='open' AND w.due_ms<=?
                    AND (p.attempt_ms IS NULL OR p.attempt_ms<w.due_ms)""",
                    (now * 1000,),
                ):
                    key = tuple(row)
                    self.ready[key] = None
                    self.ready.move_to_end(key, last=False)
            self.next_check = now + 1
        while self.ready:
            key, _ = self.ready.popitem(last=False)
            if key in sync.keys.get(key[1], ()) and sync.retries.get(key, (0,))[0] <= now:
                return key
        return None

    def start(self, key, now):
        if not enabled(self.db):
            return False
        with self.db:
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

    def resolved(self, key, mid):
        if not enabled(self.db):
            return False
        with self.db:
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
            return
        if sync.ws != "online" or sync.force_heads or not _online(self.db, sync.store.now() * 1000):
            return
        with self.db:
            self.db.execute(
                """UPDATE social_polls SET checked_ms=attempt_ms
                WHERE account_id=? AND chat_id=?
                AND EXISTS (SELECT 1 FROM accounts WHERE account_id=? AND error IS NULL)""",
                (*key, key[0]),
            )
