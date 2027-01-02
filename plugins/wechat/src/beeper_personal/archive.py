"""SQLite storage that commits each message page with its continuation."""

import json
import sqlite3
import time
from datetime import datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from zoneinfo import ZoneInfo

from .beeper import BeeperError
from .migration import initialize

NETWORKS = frozenset({"WeChat", "Telegram"})
ARCHIVE_ZONE = ZoneInfo("Asia/Shanghai")


def recent_cutoff(now: float) -> int:
    start = datetime.fromtimestamp(now, ARCHIVE_ZONE).date() - timedelta(days=7)
    return int(datetime.combine(start, day_time.min, ARCHIVE_ZONE).timestamp()) * 1000


def read_catalog(api, aid, network):
    cursor = None
    seen = set()
    chats = {}
    while True:
        batch, cursor = api.chat_page(aid, cursor)
        for chat in batch:
            if chat["network"] != network or chat["accountID"] != aid:
                raise BeeperError("Chat scope mismatch")
            chats.setdefault(chat["id"], chat)
        if cursor is None:
            return chats
        if cursor in seen:
            raise BeeperError("Cyclic chat pagination")
        seen.add(cursor)


def normalize(aid, cid, m):
    if m.get("accountID") != aid or m.get("chatID") != cid or not m.get("id"):
        raise BeeperError("Archive message scope mismatch")
    try:
        dt = datetime.fromisoformat(m["timestamp"])
        if not dt.tzinfo:
            raise ValueError
        ts = round(dt.timestamp() * 1000)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise BeeperError("Invalid message timestamp") from None
    if m.get("isDeleted") or m.get("isHidden"):
        return (
            aid,
            cid,
            m["id"],
            ts,
            m["timestamp"],
            None,
            None,
            None,
            None,
            None,
            "[]",
            None,
            1 if m.get("isDeleted") else 2,
        )
    fields = ("id", "type", "mimeType", "fileName", "fileSize", "duration", "isSticker", "isGif")
    attachments = [
        {k: item[k] for k in fields if isinstance(item.get(k), (int, str, float))}
        for item in m.get("attachments") or []
        if isinstance(item, dict)
    ]
    return (
        aid,
        cid,
        m["id"],
        ts,
        m["timestamp"],
        m.get("senderID"),
        m.get("senderName"),
        int(m["isSender"]) if isinstance(m.get("isSender"), bool) else None,
        m.get("type"),
        m.get("text"),
        json.dumps(attachments, ensure_ascii=False),
        m.get("editedTimestamp"),
        0,
    )


def delivered(item):
    """Unsent local echoes are archive data, never evidence of a reply."""
    if item.get("isSender") is not True or item.get("isDeleted") or item.get("isHidden"):
        return True
    if item.get("isPending") or item.get("isScheduled") or item.get("isFailed"):
        return False
    if "sendStatus" not in item:
        return True
    status = item["sendStatus"]
    return isinstance(status, dict) and status.get("status") == "SUCCESS"


def recent_records(key, items, since):
    records = [normalize(*key, item) for item in items]
    if since is None:
        return records, False
    visible_times = [row[3] for row in records if row[-1] == 0]
    past_window = bool(visible_times) and max(visible_times) < since
    return [row for row in records if row[3] >= since or row[-1] != 0], past_window


UPSERT = """
INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,sender_name,is_sender,kind,text,
                     attachments,edited_at,deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(account_id,chat_id,id) DO UPDATE SET
 ts=excluded.ts,timestamp=excluded.timestamp,sender_id=excluded.sender_id,sender_name=excluded.sender_name,
 is_sender=excluded.is_sender,kind=excluded.kind,text=excluded.text,attachments=excluded.attachments,
 edited_at=excluded.edited_at,deleted=excluded.deleted
WHERE messages.deleted!=1 AND
 (excluded.deleted!=0 OR messages.edited_at IS NULL OR excluded.edited_at>=messages.edited_at)
 AND (ts,timestamp,sender_id,sender_name,is_sender,kind,text,attachments,edited_at,deleted)
 IS NOT (excluded.ts,excluded.timestamp,excluded.sender_id,excluded.sender_name,excluded.is_sender,
         excluded.kind,excluded.text,excluded.attachments,excluded.edited_at,excluded.deleted)
"""


class Archive:
    def __init__(self, path: Path, clock=time.time):
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=10)
        self.on_records = None
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            initialize(self.db)
            self.db.execute("PRAGMA journal_mode=WAL")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def now(self):
        return int(self.clock())

    def meta(self, **values):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", values.items())

    def catalog(self, api, aid, network):
        if network not in NETWORKS:
            raise BeeperError("Unsupported network")
        return self.update_catalog(aid, network, read_catalog(api, aid, network))

    def update_catalog(self, aid, network, chats):
        with self.db:
            previous = self.db.execute(
                "SELECT network FROM accounts WHERE account_id=?", (aid,)
            ).fetchone()
            if previous and previous[0] != network:
                raise BeeperError("Account network changed")
            self.db.execute(
                """INSERT INTO accounts(account_id,network,last_scan) VALUES(?,?,?)
                ON CONFLICT(account_id) DO UPDATE SET last_scan=excluded.last_scan,error=NULL""",
                (aid, network, self.now()),
            )
            existing = {
                r["id"]: r for r in self.db.execute("SELECT * FROM chats WHERE account_id=?", (aid,))
            }
            self.db.executemany(
                "UPDATE chats SET active=0 WHERE account_id=? AND id=?",
                [(aid, cid) for cid in existing.keys() - chats.keys()],
            )
            self.db.executemany(
                """INSERT INTO chats(account_id,id,title,kind,archived,last_activity)
              VALUES(?,?,?,?,?,?) ON CONFLICT(account_id,id) DO UPDATE SET
              title=excluded.title,kind=excluded.kind,archived=excluded.archived,
              last_activity=excluded.last_activity,active=1""",
                [
                    (
                        aid,
                        c["id"],
                        c.get("title"),
                        c.get("type"),
                        bool(c.get("isArchived")),
                        c.get("lastActivity"),
                    )
                    for c in chats.values()
                ],
            )
            changed = {
                cid
                for cid, c in chats.items()
                if cid not in existing
                or not existing[cid]["active"]
                or existing[cid]["last_activity"] != c.get("lastActivity")
            }
            # Both the weekly archive and the live reader update this directory.
            # Persist the wake-up together with the new activity watermark.
            if changed and network == "WeChat":
                from . import legacy_scheduler as social_scheduler

                if social_scheduler.has(self.db, "social_schedule"):
                    now = self.now() * 1000
                    for cid in changed:
                        social_scheduler.enqueue(self.db, (aid, cid), now, "会话目录变化")
        return changed

    def chat(self, key):
        return self.db.execute("SELECT * FROM chats WHERE account_id=? AND id=?", key).fetchone()

    def error(self, key, reason):
        with self.db:
            self.db.execute("UPDATE chats SET error=? WHERE account_id=? AND id=?", (reason, *key))

    def _cursor(self, key, mode, cursor):
        if cursor is None:
            self.db.execute(
                "DELETE FROM cursors WHERE account_id=? AND chat_id=? AND mode=?", (*key, mode)
            )
        else:
            try:
                self.db.execute("INSERT INTO cursors VALUES(?,?,?,?)", (*key, mode, cursor))
            except sqlite3.IntegrityError:
                raise BeeperError("Cyclic message pagination") from None

    def page(self, api, key, *, history=False, since=None):
        """Advance one independent historical or head scan, returning whether more pages remain."""
        row = self.chat(key)
        if row is None or not row["active"]:
            return False
        cursor = row["older" if history else "catchup"]
        from . import social_transport

        check_hints = not history and self.on_records is not None
        before = social_transport.hints(self.db, key) if check_hints else {}
        items, older = api.message_page(key[1], cursor)
        records, past_window = recent_records(key, items, since)
        newest = items[0]["id"] if items else None
        now = self.now()
        with self.db:
            if check_hints:
                if not self.db.in_transaction:
                    self.db.execute("BEGIN IMMEDIATE")
                changed = {
                    mid
                    for mid, stamp in social_transport.hints(self.db, key).items()
                    if before.get(mid) != stamp
                }
                if changed:
                    records = [r for r in records if r[2] not in changed]
            self._store_records(key, records, items=items, notify=not history)
            if history:
                self._cursor(key, "history", older)
                self.db.execute(
                    """UPDATE chats SET older=?,backfilled=?,last_deep=?,
                    head=coalesce(head,?),last_sync=coalesce(last_sync,?),error=NULL
                    WHERE account_id=? AND id=?""",
                    (older, older is None, now if older is None else 0, newest, now, *key),
                )
                return older is not None
            # Never promote a partially scanned head. A crash can resume at the exact page.
            candidate = row["candidate"] or newest
            if past_window or any(m["id"] == row["head"] for m in items):
                older = None
            self._cursor(key, "head", older)
            if older is not None:
                self.db.execute(
                    "UPDATE chats SET catchup=?,candidate=? WHERE account_id=? AND id=?",
                    (older, candidate, *key),
                )
            else:
                self.db.execute(
                    """UPDATE chats SET catchup=NULL,candidate=NULL,
                     head=coalesce(?,head),last_sync=?,error=NULL WHERE account_id=? AND id=?""",
                    (candidate, now, *key),
                )
            return older is not None

    def reset_scan(self, key, history):
        with self.db:
            self._cursor(key, "history" if history else "head", None)
            columns = "older=NULL" if history else "candidate=NULL,catchup=NULL"
            self.db.execute("UPDATE chats SET " + columns + " WHERE account_id=? AND id=?", key)

    def _store_records(self, key, records, *, items=(), notify=True):
        self.db.executemany(UPSERT, records)
        if notify and records and self.on_records is not None:
            unsent = {item["id"] for item in items if not delivered(item)}
            ready = [r for r in records if r[2] not in unsent] if unsent else records
            from . import social_buffer

            if social_buffer.enabled(self.db):
                self.db.executemany(
                    """DELETE FROM social_ingress WHERE account_id=? AND chat_id=?
                     AND message_id=? AND (kind!='message.deleted' OR ?=1)""",
                    [(*r[:3], r[-1]) for r in ready],
                )
            self.on_records(self.db, key, ready)

    def upsert(self, key, items, *, since=None):
        records, past_window = recent_records(key, items, since)
        with self.db:
            self._store_records(key, records, items=items)
        return past_window

    def delete(self, key, ids):
        # Remember even not-yet-backfilled deletions. A stale page cannot restore their content.
        with self.db:
            self._store_records(
                key,
                [
                    (*key, mid, 0, "1970-01-01T00:00:00Z", None, None, None, None, None, "[]", None, 1)
                    for mid in ids
                    if isinstance(mid, str) and mid
                ],
            )
