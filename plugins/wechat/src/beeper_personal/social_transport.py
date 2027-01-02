"""Beeper ingestion is separate from the SQLite-only business scheduler.

WebSocket writes on its own connection, before waking the HTTP reconciler.
Only fully scoped, delivered, unambiguous records can take the inline path.
Incomplete or Matrix-alias frames are durable fetch hints, not evidence.
"""

import logging
import sqlite3

from . import social_buffer
from .archive import Archive, delivered, normalize
from .beeper import BeeperError

LOG = logging.getLogger(__name__)


def _scope(db, chat):
    if not isinstance(chat, str) or not chat:
        return None
    rows = db.execute(
        """SELECT c.account_id,c.id FROM chats c JOIN accounts a USING(account_id)
        WHERE c.id=? AND c.active=1 AND a.network='WeChat'""",
        (chat,),
    ).fetchall()
    return tuple(rows[0]) if len(rows) == 1 else None


def _inline(item, key, allowed):
    if not isinstance(item, dict):
        return False
    mid = item.get("id")
    return (
        isinstance(mid, str)
        and mid in allowed
        and not mid.startswith("$")
        and (item.get("accountID"), item.get("chatID")) == key
        and type(item.get("isSender")) is bool
        and isinstance(item.get("senderID"), str)
        and bool(item["senderID"])
        and isinstance(item.get("timestamp"), str)
        and isinstance(item.get("type"), str)
        and isinstance(item.get("text"), str)
        and not item.get("editedTimestamp")
        and not item.get("isDeleted")
        and not item.get("isHidden")
        and not item.get("isScheduled")
        and delivered(item)
    )


def persist(store, event):
    """One atomic upsert at receipt. No Beeper HTTP, model or external actions here."""
    kind = event.get("type")
    if kind not in ("message.upserted", "message.deleted") or not social_buffer.enabled(store.db):
        return
    db = store.db
    key = _scope(db, event.get("chatID"))
    if key is None:
        # Unknown account scope is resolved by a directory refresh, never guessed.
        return
    if not event.get("ids") and isinstance(event.get("entries"), list):
        event["ids"] = [
            m["id"]
            for m in event["entries"]
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m.get("id")
        ]
    ids = {i for i in event.get("ids") or [] if isinstance(i, str) and i}
    if not ids:
        return
    now = int(store.clock() * 1000)
    entries = event.get("entries")
    rows = {}
    conflicts = set()
    if kind == "message.upserted" and isinstance(entries, list):
        for item in entries:
            if not _inline(item, key, ids):
                continue
            try:
                row = normalize(*key, item)
                if not 0 < row[3] <= now + 60_000:
                    continue
                if not all(x is None or type(x) in (int, str) for x in row):
                    continue
                if rows.setdefault(row[2], row) != row:
                    conflicts.add(row[2])
            except (ValueError, TypeError, BeeperError, OverflowError):
                continue
    with db:
        db.execute("BEGIN IMMEDIATE")
        # Never overwrite a previous canonical HTTP record with a delayed notification.
        complete = set()
        insert = []
        for mid, r in rows.items():
            if mid in conflicts:
                continue
            old = db.execute(
                """SELECT account_id,chat_id,id,ts,timestamp,sender_id,sender_name,
                is_sender,kind,text,attachments,edited_at,deleted FROM messages
                WHERE account_id=? AND chat_id=? AND id=?""",
                r[:3],
            ).fetchone()
            if old and tuple(old) != r:
                continue
            # A matching page may previously have represented an unsent local echo.
            if db.execute(
                """SELECT 1 FROM social_ingress WHERE account_id=?
                AND chat_id=? AND message_id=?""",
                r[:3],
            ).fetchone():
                continue
            insert.append(r)
            complete.add(mid)
        if insert:
            store._store_records(key, insert)
        ids -= complete
        # An incomplete frame for a known merchant goes through ordinary archive sync only.
        merchant = db.execute(
            """SELECT 1 FROM messages m JOIN identities i USING(account_id,sender_id)
            JOIN person_tags t USING(person_id) JOIN chats c ON c.id=m.chat_id AND c.account_id=m.account_id
            WHERE m.account_id=? AND m.chat_id=? AND m.deleted=0 AND m.is_sender=0
            AND c.kind='single' AND t.tag_id='merchant' LIMIT 1""",
            key,
        ).fetchone()
        if merchant:
            return complete
        db.execute("""UPDATE social_polls SET checked_ms=NULL WHERE account_id=? AND chat_id=?""", key)
        db.execute(
            """UPDATE social_schedule SET interrupted=1 WHERE account_id=? AND chat_id=?
            AND started_ms IS NOT NULL""",
            key,
        )
        db.executemany(
            """INSERT INTO social_ingress VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET
            changed_ms=max(changed_ms+1,excluded.changed_ms),kind=CASE WHEN kind='message.deleted' THEN kind
            ELSE excluded.kind END,next_ms=excluded.next_ms""",
            [(*key, mid, now, kind, now + 5000) for mid in ids],
        )
        if kind == "message.upserted":
            db.executemany(
                """INSERT OR IGNORE INTO social_poll_pending
              SELECT account_id,chat_id,?,0 FROM social_polls WHERE account_id=? AND chat_id=?""",
                [(mid, *key) for mid in ids],
            )
        return complete


def listen(token, inbox, path, events):
    """Separate SQLite writer keeps accepting notifications while Beeper HTTP is busy."""
    from .wechat_listener import WeChatInbox

    store = Archive(path)
    WeChatInbox(store)

    class Sink:
        def put(self, frame):
            try:
                complete = persist(store, frame)
                if complete:
                    # A verified frame needs neither another HTTP request nor a
                    # pending hint blocking inference. Freshness was invalidated
                    # in the writer transaction, and actions still recheck it.
                    frame["ids"] = [mid for mid in frame["ids"] if mid not in complete]
                    if not frame["ids"]:
                        return
            except (sqlite3.Error, ValueError, TypeError, OverflowError) as ex:
                LOG.warning(
                    "Notification will use canonical archive reconciliation (%s)", type(ex).__name__
                )
            # Do not retain chat bodies in the transport queue.
            frame.pop("entries", None)
            inbox.put(frame)

    try:
        events(token, Sink())
    finally:
        store.close()


def hints(db, key):
    if social_buffer.enabled(db):
        return dict(
            db.execute(
                """SELECT message_id,changed_ms FROM social_ingress
              WHERE account_id=? AND chat_id=?""",
                key,
            )
        )
    return {}


def resume(sync, now):
    """Replay only unresolved hints after disconnect, a crash or an incomplete head."""
    db = sync.store.db
    if now < getattr(sync, "next_recovery", 0):
        return
    sync.next_recovery = now + 1
    if not social_buffer.enabled(db):
        return
    seen = db.execute(
        """SELECT account_id,chat_id,message_id,kind FROM social_ingress
       WHERE next_ms<=? ORDER BY next_ms LIMIT 32""",
        (now * 1000,),
    ).fetchall()
    for a, c, mid, kind in seen:
        key = (a, c)
        if sync.keys.get(c) == [key]:
            sync.event({"type": kind, "chatID": c, "ids": [mid]})
            if kind == "message.upserted":
                sync.edits[(key, mid)] = None
        else:
            sync.refresh_at = min(sync.refresh_at, now + 5)
        with db:
            db.execute(
                """UPDATE social_ingress SET next_ms=? WHERE account_id=? AND chat_id=?
                AND message_id=? AND next_ms<=?""",
                ((now + 30) * 1000, *key, mid, now * 1000),
            )


def tick(reader, now):
    """No recurring person-level HTTP checks. Only remote deltas, recovery, retries and real-action barriers."""
    if now < reader.next_tick:
        return
    db = reader.db
    if now >= reader.next_roster:
        if reader.recover:
            with db:
                db.execute("UPDATE social_schedule SET started_ms=NULL WHERE started_ms IS NOT NULL")
                db.execute(
                    """UPDATE social_schedule SET next_poll_ms=max(?,coalesce(retry_ms,0))
                    WHERE retry_ms IS NOT NULL OR EXISTS(SELECT 1 FROM chats c
                     WHERE c.account_id=social_schedule.account_id AND c.id=social_schedule.chat_id
                     AND (c.last_sync IS NULL OR c.error IS NOT NULL OR c.catchup IS NOT NULL))""",
                    (now,),
                )
        reader.recover = False
        reader.roster(now)
    with db:
        db.execute(
            """UPDATE social_schedule SET queued_ms=next_poll_ms,retry_ms=NULL
             WHERE queued_ms IS NULL AND next_poll_ms<=?""",
            (now,),
        )
        if now >= reader.next_prune:
            db.execute("DELETE FROM social_check_log WHERE at_ms<?", (now - 86_400_000,))
            reader.next_prune = now + 300000
    reader.next_tick = now + 1000
