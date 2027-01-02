"""Approved, fixed-text WeChat actions. Only Queue.tick can issue a POST."""

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .archive_api import ArchiveAPI
from .beeper import BeeperError
from .followup_store import connect
from .queue import ZONE, Queue

DAY_MS = 86_400_000
NETWORK = "WeChat"
SCHEMA = """
CREATE TABLE IF NOT EXISTS social_actions (
  id TEXT PRIMARY KEY, op TEXT NOT NULL CHECK(op IN ('send','schedule','auto_reply')),
  person_id TEXT NOT NULL, alias TEXT NOT NULL, account TEXT NOT NULL, chat_id TEXT NOT NULL,
  title TEXT NOT NULL, target_ref TEXT NOT NULL, text TEXT NOT NULL,
  keyword TEXT, due_ms INTEGER, approved_ms INTEGER NOT NULL, watermark INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('armed','queued','revoked','expired','cancelled')),
  trigger_pk INTEGER UNIQUE, job_id TEXT UNIQUE REFERENCES jobs(id)
);
CREATE INDEX IF NOT EXISTS social_armed ON social_actions(state,due_ms);
CREATE TABLE IF NOT EXISTS social_receipts (
  request_hash TEXT PRIMARY KEY, approval_hash TEXT NOT NULL, result TEXT NOT NULL
);
"""
QUERY = """SELECT s.*,j.state AS job_state,j.due AS job_due
           FROM social_actions s LEFT JOIN jobs j ON s.job_id=j.id"""
KINDS = ("TEXT", "IMAGE", "FILE", "VIDEO", "VOICE", "STICKER", "AUDIO", "LOCATION", "CONTACT")


def _now():
    return time.time_ns() // 1_000_000


def _display(ms):
    return (
        datetime.fromtimestamp(ms / 1000, ZONE).isoformat(timespec="milliseconds")
        if ms
        else "批准后立即入队"
    )


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def _safe():
    try:
        yield
    except (sqlite3.Error, OSError, OverflowError):
        raise ValueError("本机微信授权执行服务暂不可用，请先核对任务状态") from None


def _queue(data):
    q = Queue(data / "outbox.sqlite3", clock=lambda: _now() / 1000)
    with q.db() as db:
        db.executescript(SCHEMA)
    return q


def _exists(db):
    return db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='social_actions'"
    ).fetchone()


def _target(db, person):
    # A title is a display hint. The identity must have exactly one active, direct WeChat destination.
    rows = db.execute(
        """SELECT DISTINCT p.alias,i.account_id,i.sender_id,i.enabled_since_ms,c.id,c.title
           FROM identities i JOIN people p ON p.person_id=i.person_id
           JOIN accounts a ON a.account_id=i.account_id
           JOIN messages m ON m.account_id=i.account_id AND m.sender_id=i.sender_id
           JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
           WHERE p.person_id=? AND a.network='WeChat' AND c.kind='single' AND c.active=1
           AND m.is_sender=0 AND m.deleted=0 AND m.kind NOT IN ('REACTION','NOTICE')
           AND length(trim(i.sender_id))>0 LIMIT 2""",
        (person,),
    ).fetchall()
    if len(rows) != 1 or not (rows[0]["title"] or "").strip():
        raise ValueError("联系人未绑定唯一有效的微信私聊，请先核对账号和会话")
    r = rows[0]
    target = {
        "person_id": person,
        "alias": r["alias"],
        "account": r["account_id"],
        "chat_id": r["id"],
        "title": r["title"],
        "target_ref": _digest([person, *tuple(r)]),
    }
    return target, r["sender_id"]


def _view(row, now, *, job=False):
    rule = row["op"] == "auto_reply"
    state = row["job_state"] or row["state"]
    if not job and row["state"] == "revoked":
        state = "revoked"
    if rule and state in ("armed", "queued", "checking") and row["due_ms"] <= now:
        state = "expired"
    result = {
        k: row[k]
        for k in (
            "op",
            "person_id",
            "alias",
            "account",
            "chat_id",
            "title",
            "target_ref",
            "text",
            "keyword",
            "job_id",
        )
    }
    result.update(
        network=NETWORK,
        timezone=ZONE.key,
        due_ms=row["due_ms"],
        time=_display(row["due_ms"]),
        state=state,
        rule_id=row["id"] if rule else None,
        max_replies=1 if rule else None,
        can_revoke=rule and state in ("armed", "queued", "checking"),
        can_cancel=row["op"] == "schedule" and state in ("queued", "checking"),
    )
    return result


def _cancel_target(db, payload, now):
    revoke = payload["op"] == "revoke"
    key = "rule_id" if revoke else "job_id"
    ident = payload.get(key)
    if not isinstance(ident, str) or not ident:
        raise ValueError("请指定要撤销的微信授权规则或预约任务")
    where = "s.op='auto_reply' AND s.id=?" if revoke else "s.op='schedule' AND s.job_id=?"
    row = db.execute(QUERY + " WHERE " + where, (ident,)).fetchone() if _exists(db) else None
    if not row:
        raise ValueError("找不到本通道的微信规则或预约")
    view = _view(row, now)
    if not view["can_revoke" if revoke else "can_cancel"]:
        raise ValueError("授权已失效或发送已开始，无法撤销")
    # An armed rule may now have a queued job. Revoke the same approval in either state.
    for field in ("state", "can_cancel", "can_revoke"):
        view.pop(field)
    if revoke:
        view["job_id"] = None
    view["op"] = payload["op"]
    return view, row


def _preview(db, payload, now):
    op = payload.get("op")
    person = payload.get("person_id")
    text = payload.get("text")
    due = payload.get("due_ms")
    keyword = payload.get("keyword")
    if op not in ("send", "schedule", "auto_reply") or not isinstance(person, str) or not person.strip():
        raise ValueError("需指定微信操作及已绑定联系人")
    if not isinstance(text, str) or not text.strip() or len(text) > 4000 or "\x00" in text:
        raise ValueError("请填写 1 至 4000 字的固定消息正文")
    if op == "send":
        if due is not None:
            raise ValueError("即时发送不接受预约时间")
    elif type(due) is not int or not now < due < 253402214399000:
        raise ValueError("请提供有效的未来时间")
    if keyword not in (None, "") and (
        op != "auto_reply" or not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 256
    ):
        raise ValueError("自动回复关键词需为 1 至 256 字的非空文本")
    if op == "auto_reply" and due - now > DAY_MS:
        raise ValueError("自动回复最长期限为 24 小时")
    target, _ = _target(db, person)
    return {
        **target,
        "op": op,
        "network": NETWORK,
        "text": text,
        "timezone": ZONE.key,
        "time": _display(due),
        "due_ms": due,
        "keyword": keyword or None,
        "rule_id": None,
        "job_id": None,
        "max_replies": 1 if op == "auto_reply" else None,
    }


def social_preview(data: Path, payload: dict) -> dict:
    """Read-only. Does not create a draft in the general-purpose queue."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("无效的微信操作")
    with _safe():
        if payload.get("op") in ("revoke", "cancel"):
            with connect(data / "outbox.sqlite3") as db:
                return _cancel_target(db, payload, _now())[0]
        with connect(data / "archive.sqlite3") as db:
            return _preview(db, payload, _now())


def _enqueue(db, q, row, now, trigger_pk=None):
    job = "wx." + secrets.token_urlsafe(18)
    # Queue works at second precision. Round scheduled timestamps up, never send early.
    second = now // 1000
    due = (row["due_ms"] + 999) // 1000 if row["op"] == "schedule" else second
    q._enqueue(
        db,
        job,
        row["account"],
        row["chat_id"],
        NETWORK,
        row["title"],
        row["text"],
        due,
        second,
        "wechat_authorized",
    )
    db.execute(
        "UPDATE social_actions SET state='queued',job_id=?,trigger_pk=? WHERE id=?",
        (job, trigger_pk, row["id"]),
    )
    return job


def _cancel(db, q, payload, preview, now):
    current, row = _cancel_target(db, payload, now)
    if current != preview:
        raise ValueError("规则或预约目标已变更，请重新核对")
    state = "revoked" if payload["op"] == "revoke" else "cancelled"
    if row["job_id"]:
        db.execute(
            "UPDATE jobs SET state='cancelled',updated=?,version=version+1 WHERE id=?",
            (now // 1000, row["job_id"]),
        )
        q._event(db, row["job_id"], now // 1000, "cancelled", state)
    db.execute("UPDATE social_actions SET state=? WHERE id=?", (state, row["id"]))
    return {
        "ok": True,
        "op": payload["op"],
        "state": state,
        "rule_id": current["rule_id"],
        "job_id": row["job_id"],
    }


def social_execute(data: Path, request_id: str, payload: dict, preview: dict) -> dict:
    """Caller has verified explicit approval. Persist its receipt atomically with the job or rule."""
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or not isinstance(payload, dict)
        or not isinstance(preview, dict)
    ):
        raise ValueError("无效的微信授权请求")
    key, scope = _digest(request_id), _digest([payload, preview])
    with _safe():
        q = _queue(data)
        with q.db(True) as db:
            receipt = db.execute("SELECT * FROM social_receipts WHERE request_hash=?", (key,)).fetchone()
            if receipt:
                if receipt["approval_hash"] != scope:
                    raise ValueError("同一授权请求不能更改操作")
                return json.loads(receipt["result"])
            now = _now()
            if payload.get("op") in ("revoke", "cancel"):
                result = _cancel(db, q, payload, preview, now)
            else:
                with connect(data / "archive.sqlite3") as archive:
                    approved = _preview(archive, payload, now)
                    if approved != preview:
                        raise ValueError("微信绑定、内容或授权范围已变化，请重新核对")
                    watermark = archive.execute(
                        "SELECT coalesce(max(msg_pk),0) FROM messages"
                    ).fetchone()[0]
                rule = approved["op"] == "auto_reply"
                if not rule and not _alive(db, now):
                    raise ValueError("微信发送进程离线，请恢复后重新核对")
                aid = (
                    "rule." + secrets.token_urlsafe(18)
                    if rule
                    else "action." + secrets.token_urlsafe(18)
                )
                db.execute(
                    """INSERT INTO social_actions(id,op,person_id,alias,account,chat_id,title,target_ref,
                    text,keyword,due_ms,approved_ms,watermark,state)
                    VALUES(:id,:op,:person_id,:alias,:account,:chat_id,:title,:target_ref,
                    :text,:keyword,:due_ms,:approved_ms,:watermark,'armed')""",
                    {**approved, "id": aid, "approved_ms": now, "watermark": watermark},
                )
                job = None if rule else _enqueue(db, q, {**approved, "id": aid}, now)
                result = {
                    "ok": True,
                    "op": approved["op"],
                    "rule_id": aid if rule else None,
                    "job_id": job,
                    "state": "armed" if rule else "queued",
                }
            db.execute("INSERT INTO social_receipts VALUES(?,?,?)", (key, scope, json.dumps(result)))
            return result


def _alive(db, now):
    beat = db.execute("SELECT heartbeat FROM worker WHERE id=1").fetchone()
    return bool(beat and 0 <= now // 1000 - beat[0] < 60)


def _incoming(archive, row, now):
    target, sender = _target(archive, row["person_id"])
    if target["target_ref"] != row["target_ref"]:
        raise ValueError("微信绑定已变化")
    return archive.execute(
        """SELECT m.* FROM messages m JOIN message_work w USING(msg_pk)
           WHERE w.source='live' AND w.change_key='initial' AND w.state='done'
             AND m.account_id=? AND m.chat_id=? AND m.sender_id=? AND m.is_sender=0
             AND m.deleted=0 AND m.edited_at IS NULL AND m.kind NOT IN ('NOTICE','REACTION')
             AND m.msg_pk>? AND m.ts>? AND m.ts<=? AND m.ts<?
             AND (? IS NULL OR instr(m.text,?)>0)
             AND (? IS NULL OR m.msg_pk=?)
           ORDER BY m.ts,m.msg_pk""",
        (
            row["account"],
            row["chat_id"],
            sender,
            row["watermark"],
            row["approved_ms"],
            now,
            row["due_ms"],
            row["keyword"],
            row["keyword"],
            row["trigger_pk"],
            row["trigger_pk"],
        ),
    )


def social_tick(data: Path):
    """Match verified live events only. Queue owns the final GET and all delivery attempts."""
    outbox = data / "outbox.sqlite3"
    if not outbox.is_file():
        return 0
    with _safe():
        with connect(outbox) as db:
            if not _exists(db):
                return 0
        q = _queue(data)
        count = 0
        with q.db(True) as db:
            now = _now()
            db.execute(
                "UPDATE social_actions SET state='expired' WHERE state='armed' AND due_ms<=?", (now,)
            )
            if not _alive(db, now):
                return 0
            active = db.execute(
                "SELECT * FROM social_actions WHERE state='armed' ORDER BY approved_ms,id"
            ).fetchall()
            if not active:
                return 0
            with connect(data / "archive.sqlite3") as archive:
                for row in active:
                    try:
                        candidates = _incoming(archive, row, now)
                    except ValueError:
                        continue
                    for msg in candidates:
                        if (
                            msg["kind"] not in KINDS
                            or db.execute(
                                "SELECT 1 FROM social_actions WHERE trigger_pk=?", (msg["msg_pk"],)
                            ).fetchone()
                        ):
                            continue
                        _enqueue(db, q, row, now, msg["msg_pk"])
                        count += 1
                        break
        return count


def delivery_authorized(db, job):
    """Last time and content fence under Queue's transition lock."""
    row = db.execute("SELECT * FROM social_actions WHERE job_id=?", (job["id"],)).fetchone()
    return bool(
        row
        and row["state"] == "queued"
        and job["network"] == NETWORK
        and row["account"] == job["account_id"]
        and row["chat_id"] == job["chat_id"]
        and row["title"] == job["title"]
        and row["text"] == job["text"]
        and (row["op"] != "schedule" or job["due"] == (row["due_ms"] + 999) // 1000)
        and (row["op"] != "auto_reply" or _now() < row["due_ms"])
    )


def verify_recipient(path, job, api, chat):
    """Fail closed before posting. Re-fetch the authoritative trigger for auto replies."""
    try:
        if (
            chat.get("network") != NETWORK
            or chat.get("type") != "single"
            or chat.get("isReadOnly") is not False
        ):
            raise ValueError
        with connect(path) as db:
            if not delivery_authorized(db, job):
                raise ValueError
            row = db.execute("SELECT * FROM social_actions WHERE job_id=?", (job["id"],)).fetchone()
        archive_path = path.with_name("archive.sqlite3")
        with connect(archive_path) as archive:
            if row["op"] != "auto_reply":
                target, _ = _target(archive, row["person_id"])
                if target["target_ref"] != row["target_ref"]:
                    raise ValueError
                return
            source = _incoming(archive, row, _now()).fetchone()
            if not row["trigger_pk"] or not source or source["kind"] not in KINDS:
                raise ValueError
        live = ArchiveAPI.lookup(api, row["chat_id"], source["id"])
        if (
            not live
            or live.get("accountID") != row["account"]
            or live.get("senderID") != source["sender_id"]
            or live.get("isSender") is not False
            or live.get("type") != source["kind"]
            or live.get("isHidden")
            or live.get("isDeleted")
            or live.get("editedTimestamp")
            or live.get("text") != source["text"]
        ):
            raise ValueError
        stamp = datetime.fromisoformat(live["timestamp"])
        if not stamp.tzinfo or round(stamp.timestamp() * 1000) != source["ts"]:
            raise ValueError
        # The GET can block while the local listener receives a retraction or a rebind.
        with connect(archive_path) as archive:
            if _incoming(archive, row, _now()).fetchone() != source:
                raise ValueError
    except (KeyError, ValueError, TypeError, sqlite3.Error, OSError, OverflowError):
        raise BeeperError("WeChat authorization or message changed") from None


def social_status(data: Path) -> dict:
    path = data / "outbox.sqlite3"
    status = {"rules": [], "jobs": [], "worker_alive": False}
    if not path.is_file():
        return status
    with _safe(), connect(path) as db:
        now = _now()
        status["worker_alive"] = _alive(db, now)
        if _exists(db):
            for row in db.execute(
                QUERY + " WHERE s.op='auto_reply' ORDER BY s.state='armed' DESC,s.approved_ms DESC"
            ):
                status["rules"].append(_view(row, now))
            for row in db.execute(QUERY + " WHERE j.id IS NOT NULL ORDER BY j.due DESC LIMIT 100"):
                job = _view(row, now, job=True)
                job["due_ms"] = row["job_due"] * 1000
                job["time"] = _display(job["due_ms"])
                status["jobs"].append(job)
    return status
