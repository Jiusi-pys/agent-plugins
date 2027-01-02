"""Only the tailnet UI can consume a pending request. Agent tools may stage or inspect."""

import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from .apple_actions import apple_status, create_reminder, reminder_status
from .social_actions import social_execute, social_preview, social_status

TZ = ZoneInfo("Asia/Shanghai")
TTL = 600000
REQUIRED = {
    "send": {"person_id", "text"},
    "schedule": {"person_id", "text", "due_ms"},
    "auto_reply": {"person_id", "text", "due_ms"},
    "reminder": {"title", "due_ms"},
    "revoke": {"rule_id"},
    "cancel": {"job_id"},
}
DEFINITIONS = [
    (
        "auto_reply",
        "自动回复",
        "仅匹配授权后收到的下一条合格微信私聊，可限定关键词。",
        "单个已绑定联系人，固定正文，24 小时内最多一次。",
    ),
    (
        "send",
        "主动发送",
        "批准后加入微信发送队列，发送前复核身份和会话。",
        "单个已绑定联系人，按预览全文发送一次。",
    ),
    (
        "schedule",
        "预约发送",
        "按北京时间安排发送，执行前可申请取消。",
        "单个已绑定联系人，固定正文和时间，一次执行。",
    ),
    (
        "reminder",
        "Apple 提醒",
        "由在线配对的 Mac 创建带闹钟的提醒，等待 EventKit 回执。",
        "当前系统默认提醒清单，仅创建一条。不批量转写模拟记录。",
    ),
    ("revoke", "撤销规则", "停止一条尚未发送的自动回复。", "仅限本控制台已批准的自动回复。"),
    ("cancel", "取消预约", "取消一条尚未发送的预约。", "仅限本控制台已批准的预约。"),
]


def now_ms():
    return time.time_ns() // 1_000_000


def capabilities(data):
    apple = apple_status(data)
    apple["reason"] = (
        "已连接，逐条核准"
        if apple["ready"]
        else {
            "offline": "等待 Mac 上线",
            "upgrade_required": "等待更新 Mac 桥接程序",
            "unauthorized": "需要在 Mac 授权提醒事项",
            "no_writable_default": "没有可写的默认清单",
        }.get(apple["reason"], "等待 Mac 连接")
    )
    status = social_status(data)
    ready = status["worker_alive"]
    return {
        "apple": apple,
        "capabilities": [
            {
                "op": op,
                "name": name,
                "description": desc,
                "scope": scope,
                "approval": "私网控制页逐条批准，预览 10 分钟有效。",
                "ready": apple["ready"] if op == "reminder" else ready or op in ("revoke", "cancel"),
            }
            for op, name, desc, scope in DEFINITIONS
        ],
    }


@contextmanager
def store(data):
    path = data / "social-approvals.sqlite3"
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
    with closing(sqlite3.connect(path, timeout=4)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.execute("""CREATE TABLE IF NOT EXISTS requests(
                request_id TEXT PRIMARY KEY, op TEXT NOT NULL, source TEXT NOT NULL,
                created_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
                state TEXT NOT NULL, payload TEXT, preview TEXT, result TEXT)""")
        db.execute("BEGIN IMMEDIATE")
        with db:
            db.execute(
                "UPDATE requests SET state='expired',payload=NULL,preview=NULL WHERE state='pending' AND expires_ms<=?",
                (now_ms(),),
            )
            yield db


def _preview(data, payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("op"), str):
        raise ValueError("请选择有效操作")  # noqa: TRY004
    op = payload["op"]
    fields = set(payload) - {"op"}
    if op not in REQUIRED or fields - ({"keyword"} if op == "auto_reply" else set()) != REQUIRED[op]:
        raise ValueError("操作参数不全或含无关字段")
    for field in fields:
        val = payload[field]
        if field == "due_ms":
            if type(val) is not int or not now_ms() < val < 253402214399000:
                raise ValueError("请选择有效的未来时间")
        elif (
            not isinstance(val, str)
            or len(val) > 4000
            or any(c in val for c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\x00")
        ):
            raise ValueError("字段格式无效")
    if op != "reminder":
        return social_preview(data, payload)
    title = payload["title"]
    if not title.strip() or not title.isprintable() or len(title) > 200:
        raise ValueError("请输入 1 至 200 字的单行标题")
    if not apple_status(data)["ready"]:
        raise ValueError("Mac 当前无法接收提醒，请检查授权、默认清单和在线连接。不会积压。")
    return dict(
        **payload,
        network="Apple 提醒事项",
        scope="配对 Mac 的系统默认提醒清单，单次创建并设置闹钟。",
        timezone=TZ.key,
        time=datetime.fromtimestamp(payload["due_ms"] / 1000, TZ).isoformat(),
    )


def stage(data, payload, source):
    preview = _preview(data, payload)
    now = now_ms()
    uid = uuid.uuid4().hex
    expiry = min(now + TTL, payload.get("due_ms", now + TTL))
    if expiry <= now:
        raise ValueError("操作时间已过")
    with store(data) as db:
        if db.execute("SELECT count(*) FROM requests WHERE state='pending'").fetchone()[0] >= 50:
            raise ValueError("请先核对现有待审批请求")
        db.execute(
            "INSERT INTO requests VALUES(?,?,?,?,?,'pending',?,?,NULL)",
            (uid, payload["op"], source, now, expiry, json.dumps(payload), json.dumps(preview)),
        )
    return {
        "request_id": uid,
        "created_ms": now,
        "expires_ms": expiry,
        "source": source,
        "op": payload["op"],
        "state": "pending",
        "preview": preview,
    }


def _get(db, uid):
    if not isinstance(uid, str) or len(uid) != 32:
        raise ValueError("请求编号无效")
    row = db.execute("SELECT * FROM requests WHERE request_id=?", (uid,)).fetchone()
    if not row:
        raise ValueError("请求不存在")
    return dict(row)


def _public(data, row):
    row.pop("payload", None)
    for k in ("result", "preview"):
        val = row.pop(k, None)
        if val:
            row[k] = json.loads(val)
    if row["op"] == "reminder" and row["state"] in ("executing", "dispatched", "issued", "unknown"):
        result = reminder_status(data, row["request_id"])
        if result["status"] != "not_found":
            row["result"] = result
            row["state"] = "issued" if result["status"] == "pending" else result["status"]
    if row["state"] == "executing" and now_ms() > row["expires_ms"] + 60000:
        row["state"] = "unknown"
    return row


def inspect(data, uid):
    with store(data) as db:
        row = _get(db, uid)
    item = _public(data, row)
    if item["op"] != "reminder" and item["state"] in ("queued", "armed"):
        result = item["result"]
        status = social_status(data)
        for record in status["rules" if item["op"] == "auto_reply" else "jobs"]:
            if (result.get("rule_id") and record.get("rule_id") == result["rule_id"]) or (
                result.get("job_id") and record.get("job_id") == result["job_id"]
            ):
                item["state"] = result["state"] = record["state"]
                break
    return item


def control(data):
    with store(data) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM requests ORDER BY created_ms DESC LIMIT 150")]
    items = [_public(data, r) for r in rows]
    status = social_status(data)
    return dict(
        pending=[i for i in items if i["state"] == "pending"],
        history=[i for i in items if i["state"] != "pending"][:50],
        **status,
    )


def decide(data, uid, approve):
    if type(approve) is not bool:
        raise ValueError("须明确批准或拒绝")
    with store(data) as db:
        row = _get(db, uid)
        if row["state"] != "pending" or row["expires_ms"] <= now_ms():
            raise ValueError("该请求已处理或已过期，请刷新核对")
        db.execute(
            "UPDATE requests SET state=?,payload=NULL,preview=NULL WHERE request_id=?",
            ("executing" if approve else "rejected", uid),
        )
    if not approve:
        return {"state": "rejected", "request_id": uid}
    payload, preview = json.loads(row["payload"]), json.loads(row["preview"])
    error = None
    try:
        if row["expires_ms"] <= now_ms():
            raise ValueError("确认已过期")
        if row["op"] == "reminder":
            result = create_reminder(
                data, request_id=uid, title=payload["title"], due_ms=payload["due_ms"]
            )
            state = "issued" if result["status"] == "pending" else result["status"]
        else:
            result = social_execute(data, uid, payload, preview)
            state = result["state"]
    except ValueError as exc:
        result, state, error = {}, "failed", str(exc)
    except Exception:  # noqa: BLE001 - ambiguous dispatch must never be replayed
        result, state, error = {}, "unknown", "未取得明确回执。请核对后再操作，不要重复批准。"
    with store(data) as db:
        db.execute(
            "UPDATE requests SET state=?,result=? WHERE request_id=?", (state, json.dumps(result), uid)
        )
    if error:
        raise ValueError(error)
    return {"request_id": uid, "state": state, "result": result}
