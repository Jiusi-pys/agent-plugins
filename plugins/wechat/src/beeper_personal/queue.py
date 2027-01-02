"""Durable one-shot outbox. The only transition allowed to issue a POST is checking -> sending."""

import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .beeper import BeeperError, BeeperSendFailed, Unavailable

ZONE = ZoneInfo("Asia/Shanghai")
GRACE = 120
DRAFT_TTL = 600
LEASE = 90


def stamp(ts):
    return datetime.fromtimestamp(ts, ZONE).isoformat() if ts is not None else None


def parse_time(value: str) -> int:
    if "T" not in value and " " not in value:
        raise ValueError("请输入包含日期和时间的 ISO 8601 时间")
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZONE)
        return int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError("时间无效，示例 2030-06-20T09:30:00+08:00") from None


def external(row):
    data = dict(row)
    for key in ("due", "updated", "created", "expires", "at"):
        if key in data:
            data[key] = stamp(data[key])
    data.pop("next_check", None)
    return data


def _network_filter(allowed):
    """None is unrestricted for internal callers. An empty allowlist matches no jobs."""
    if allowed is None:
        return "1", ()
    networks = tuple(allowed)
    if not networks:
        return "0", ()
    return "jobs.network IN (" + ",".join("?" for _ in networks) + ")", networks


class Queue:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY, account_id TEXT NOT NULL, chat_id TEXT NOT NULL,
              network TEXT NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL,
              due INTEGER NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
              state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
              pending_id TEXT, message_id TEXT, next_check INTEGER, reason TEXT);
            CREATE INDEX IF NOT EXISTS due_jobs ON jobs(state, due);
            CREATE TABLE IF NOT EXISTS drafts(
              draft_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, expected_version INTEGER,
              account_id TEXT NOT NULL, chat_id TEXT NOT NULL, network TEXT NOT NULL,
              title TEXT NOT NULL, text TEXT NOT NULL, due INTEGER,
              expires INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events(
              seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, at INTEGER NOT NULL,
              state TEXT NOT NULL, reason TEXT);
            CREATE INDEX IF NOT EXISTS by_job ON events(job_id,seq);
            CREATE TABLE IF NOT EXISTS worker(id INTEGER PRIMARY KEY, heartbeat INTEGER);
            """)

    def now(self):
        return int(self.clock())

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _job(db, job_id):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError("任务不存在")
        return row

    @staticmethod
    def _event(db, job_id, now, state, reason=None):
        db.execute(
            "INSERT INTO events(job_id,at,state,reason) VALUES(?,?,?,?)", (job_id, now, state, reason)
        )

    def get(self, job_id):
        with self.db() as db:
            return external(self._job(db, job_id))

    def jobs(self, state=None, limit=20, allowed=None):
        predicate, networks = _network_filter(allowed)
        with self.db() as db:
            rows = db.execute(
                f"""SELECT * FROM jobs WHERE (? IS NULL OR state=?) AND {predicate}
              ORDER BY CASE WHEN state='queued' THEN 0 ELSE 1 END,
                       CASE WHEN state='queued' THEN due ELSE -updated END, rowid DESC LIMIT ?""",
                (state, state, *networks, limit),
            )
            return [external(r) for r in rows]

    def history(self, job_id=None, limit=40, allowed=None):
        predicate, networks = _network_filter(allowed)
        with self.db() as db:
            rows = db.execute(
                f"""SELECT events.* FROM events JOIN jobs ON jobs.id=events.job_id
                    WHERE (? IS NULL OR job_id=?) AND {predicate}
                    ORDER BY seq DESC LIMIT ?""",
                (job_id, job_id, *networks, limit),
            )
            return [external(r) for r in rows]

    def preview(self, chat, text, when=None, edit=None):
        if edit and edit["id"].startswith("wx."):
            raise ValueError("此任务由微信授权页管理，请在原处取消后重新申请")
        if not text.strip() or len(text) > 4000:
            raise ValueError("文本不能为空，最多 4000 字符")
        due = parse_time(when) if when is not None else None
        now = self.now()
        if due is not None and due <= now:
            raise ValueError("预约时间必须在未来")
        if not chat.get("title") or not chat.get("network"):
            raise ValueError("无法确认会话名称或平台")
        did = secrets.token_urlsafe(18)
        jid = edit["id"] if edit else secrets.token_urlsafe(15)
        with self.db(True) as db:
            db.execute("DELETE FROM drafts WHERE expires<=? AND used=0", (now,))
            db.execute(
                """INSERT INTO drafts(draft_id,job_id,expected_version,account_id,
                       chat_id,network,title,text,due,expires) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    did,
                    jid,
                    edit["version"] if edit else None,
                    chat["accountID"],
                    chat["id"],
                    chat["network"],
                    chat["title"],
                    text,
                    due,
                    now + DRAFT_TTL,
                ),
            )
            result = external(db.execute("SELECT * FROM drafts WHERE draft_id=?", (did,)).fetchone())
            result.pop("used")
            result["action"] = "update" if edit else ("schedule" if when else "send_now")
            result["requires_confirmation"] = True
            return result

    def _enqueue(self, db, jid, account_id, chat_id, network, title, text, due, now, reason):
        """Insert a confirmed job and its audit record in the caller's transaction."""
        db.execute(
            """INSERT INTO jobs(id,account_id,chat_id,network,title,text,due,created,
            updated,state) VALUES(?,?,?,?,?,?,?,?,?,'queued')""",
            (jid, account_id, chat_id, network, title, text, due, now, now),
        )
        self._event(db, jid, now, "queued", reason)

    def confirm(self, draft_id, allowed=None):
        with self.db(True) as db:
            now = self.now()
            d = db.execute("SELECT * FROM drafts WHERE draft_id=?", (draft_id,)).fetchone()
            if not d or (allowed is not None and d["network"] not in allowed):
                raise ValueError("预览不存在或已过期")
            jid = d["job_id"]
            if jid.startswith("wx."):
                raise ValueError("微信授权任务不能通过普通草稿确认")
            if d["used"]:
                return external(self._job(db, jid))
            if d["expires"] <= now or (d["due"] is not None and d["due"] <= now):
                raise ValueError("预览或预约时间已过期，请重新预览")
            if d["expected_version"] is not None:
                result = db.execute(
                    """UPDATE jobs SET text=?,due=?,updated=?,version=version+1
                    WHERE id=? AND version=? AND state='queued' AND due>? AND account_id=?
                    AND chat_id=? AND title=? AND network=?""",
                    (
                        d["text"],
                        d["due"],
                        now,
                        jid,
                        d["expected_version"],
                        now,
                        d["account_id"],
                        d["chat_id"],
                        d["title"],
                        d["network"],
                    ),
                )
                if result.rowcount != 1:
                    raise ValueError("原任务已变更或开始执行，请重新查询")
                self._event(db, jid, now, "queued", "updated")
            else:
                self._enqueue(
                    db,
                    jid,
                    d["account_id"],
                    d["chat_id"],
                    d["network"],
                    d["title"],
                    d["text"],
                    d["due"] or now,
                    now,
                    "confirmed",
                )
            db.execute("UPDATE drafts SET used=1,text='' WHERE draft_id=?", (draft_id,))
            return external(self._job(db, jid))

    def cancel(self, job_id):
        with self.db(True) as db:
            job = self._job(db, job_id)
            if job["id"].startswith("wx."):
                raise ValueError("此任务由微信授权页管理，请在原处申请取消或撤销")
            if job["state"] == "cancelled":
                return external(job)
            if job["state"] != "queued":
                raise ValueError("任务已开始执行或已结束，不能取消")
            now = self.now()
            db.execute("UPDATE jobs SET state='cancelled',updated=? WHERE id=?", (now, job_id))
            self._event(db, job_id, now, "cancelled")
            return external(self._job(db, job_id))

    def status(self, allowed=None):
        predicate, networks = _network_filter(allowed)
        with self.db() as db:
            beat = db.execute("SELECT heartbeat FROM worker WHERE id=1").fetchone()
            return {
                "heartbeat": stamp(beat[0]) if beat else None,
                "worker_alive": bool(beat and 0 <= self.now() - beat[0] < 60),
                "counts": dict(
                    db.execute(
                        f"SELECT state,COUNT(*) FROM jobs WHERE {predicate} GROUP BY state", networks
                    )
                ),
            }

    def claim(self):
        with self.db(True) as db:
            now = self.now()
            db.execute(
                """INSERT INTO worker VALUES(1,?) ON CONFLICT(id)
                          DO UPDATE SET heartbeat=excluded.heartbeat WHERE heartbeat<=? OR heartbeat>?""",
                (now, now - 10, now),
            )
            db.execute("DELETE FROM drafts WHERE used=0 AND expires<=?", (now,))
            for row in db.execute(
                """SELECT id,state FROM jobs WHERE state IN ('checking','sending')
                                      AND updated<=?""",
                (now - LEASE,),
            ).fetchall():
                new = "unknown" if row["state"] == "sending" else "queued"
                db.execute(
                    "UPDATE jobs SET state=?,updated=?,reason='interrupted',version=version+1 WHERE id=?",
                    (new, now, row["id"]),
                )
                self._event(db, row["id"], now, new, "interrupted")
            row = db.execute(
                """SELECT * FROM jobs WHERE (state='queued' AND due<=? AND coalesce(next_check,0)<=?)
                   OR (state='pending' AND next_check<=?)
                   ORDER BY CASE WHEN state='queued' THEN due ELSE next_check END LIMIT 1""",
                (now, now, now),
            ).fetchone()
            if not row:
                return None
            if row["state"] == "pending":
                db.execute("UPDATE jobs SET next_check=? WHERE id=?", (now + 15, row["id"]))
            else:
                db.execute(
                    "UPDATE jobs SET state='checking',updated=?,reason=NULL WHERE id=?", (now, row["id"])
                )
                self._event(db, row["id"], now, "checking")
            return dict(row)

    def transition(self, row, old, new, reason=None, *, pending=None, final=None):
        with self.db(True) as db:
            now = self.now()
            if new == "sending" and not row["due"] <= now <= row["due"] + GRACE:
                new, reason = "expired", "outside_delivery_window"
            if new == "sending" and row["id"].startswith("wx."):
                from .social_actions import delivery_authorized

                if not delivery_authorized(db, row):
                    new, reason = "expired", "wechat_authorization_invalid"
            result = db.execute(
                """UPDATE jobs SET state=?,updated=?,reason=?,
                   pending_id=COALESCE(?,pending_id),message_id=?,next_check=?
                   WHERE id=? AND state=? AND version=?""",
                (
                    new,
                    now,
                    reason,
                    pending,
                    final,
                    now if new == "pending" else (now + 10 if new == "queued" else None),
                    row["id"],
                    old,
                    row["version"],
                ),
            )
            if result.rowcount:
                self._event(db, row["id"], now, new, reason)
            return result.rowcount == 1 and new != "expired"

    def tick(self, api, allowed):
        row = self.claim()
        if not row:
            return False
        if row["state"] == "pending":
            try:
                message_id = api.confirm(row["chat_id"], row["pending_id"])
            except BeeperSendFailed:
                self.transition(row, "pending", "failed", "delivery_failed")
                return True
            except BeeperError:
                message_id = None
            if message_id:
                self.transition(row, "pending", "sent", final=message_id)
            elif self.now() - row["updated"] >= 180:
                self.transition(row, "pending", "unknown", "receipt_timeout")
            return True

        if self.now() > row["due"] + GRACE:
            self.transition(row, "checking", "expired", "missed_deadline")
            return True
        try:
            chat = api.resolve(row["account_id"], row["chat_id"])
            if row["id"].startswith("wx."):
                from .social_actions import verify_recipient

                verify_recipient(self.path, row, api, chat)
        except Unavailable:
            if self.now() + 10 <= row["due"] + GRACE:
                self.transition(row, "checking", "queued", "waiting_for_beeper")
            else:
                self.transition(row, "checking", "failed", "beeper_unavailable")
            return True
        except BeeperError:
            self.transition(row, "checking", "failed", "preflight_failed")
            return True
        if (
            row["network"] not in allowed
            or chat.get("title") != row["title"]
            or chat.get("network") != row["network"]
            or chat.get("accountID") != row["account_id"]
            or chat.get("id") != row["chat_id"]
        ):
            self.transition(row, "checking", "failed", "recipient_changed_or_disabled")
            return True
        if not self.transition(row, "checking", "sending"):
            return True
        try:
            pending = api.send(row["chat_id"], row["text"])
        except BeeperError:
            self.transition(row, "sending", "unknown", "post_unconfirmed")
        else:
            self.transition(row, "sending", "pending", pending=pending)
        return True
