"""Scoped, offline execution store for an explicitly selected timeline.

Use a query-only source and a disposable memory database. Network access is
confined to the same two tool-free inference adapters used on live input.
No scheduling, reporting, approvals, grants or delivery workers are started.
The optional publish step copies only verified audit entries to the replay
namespace. Nothing in that namespace can be consumed by live workers.
"""

import sqlite3
from contextlib import closing

from . import social_audit as audit
from . import social_context, social_triage
from . import social_lifecycle as life
from .followup_store import milliseconds
from .migration import initialize
from .wechat_listener import transaction


def _copy(src, dst, table, where, args):
    rows = src.execute(f"SELECT * FROM {table} WHERE {where}", args)
    fields = [r[0] for r in rows.description]
    dst.executemany(
        f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})", rows
    )


def _prepare(src, dst, background, turns):
    keys = (*background, *turns)
    if (
        not turns
        or len(keys) > 20
        or len(set(keys)) != len(keys)
        or any(type(pk) is not int or pk <= 0 for pk in keys)
    ):
        raise ValueError("请选择同一窗口内的有效消息")
    r = life._input(src, turns[-1])
    if not r or not life._current(src, r):
        raise ValueError("当前私聊已失效")
    history = social_context.history_info(src, r["msg_pk"])
    visible = social_context.build(src, r["msg_pk"], [])["messages"]
    if any(pk not in history["historical"] for pk in background) or [
        m["msg_pk"] for m in visible if m["msg_pk"] in keys
    ] != list(keys):
        raise ValueError("消息范围、绑定或先后顺序不符")
    for pk in turns:
        item = life._input(src, pk)
        if (
            not item
            or life._scope(r) != life._scope(item)
            or not item["valid"]
            or item["state"] != "done"
        ):
            raise ValueError("触发消息未完成原始处理")
    initialize(dst)
    start = int(src.execute("SELECT value FROM meta WHERE key='social_context_since'").fetchone()[0])
    social_triage.enable(dst, start)
    person, account, chat, _ = life._scope(r)
    with dst:
        _copy(src, dst, "accounts", "account_id=?", (account,))
        _copy(src, dst, "chats", "account_id=? AND id=?", (account, chat))
        _copy(src, dst, "people", "person_id=?", (person,))
        _copy(src, dst, "identities", "person_id=? AND account_id=?", (person, account))
        _copy(src, dst, "person_tags", "person_id=?", (person,))
        _copy(src, dst, "person_subscriptions", "person_id=?", (person,))
        placeholders = ",".join("?" for _ in keys)
        for table in ("messages", "message_work"):
            _copy(src, dst, table, f"msg_pk IN ({placeholders})", keys)
        _copy(src, dst, "social_inputs", f"msg_pk IN ({','.join('?' for _ in turns)})", turns)
        dst.execute(
            "UPDATE social_inputs SET state='queued',lease=0,attempts=0,engine=NULL,dirty=0,watch_id=NULL,game_id=NULL"
        )
        dst.execute("UPDATE accounts SET error=NULL")
        dst.execute("UPDATE chats SET catchup=NULL,error=NULL")


def run(source, background, turns, *, extract=None, propose=None):
    """Return metadata only. Historical IDs are never analysis targets."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        _prepare(source, db, background, turns)
        results = []
        for idx, pk in enumerate(turns):
            now = life._input(db, pk)["ts"]
            if not life.analyze_one(
                db, clock=lambda t=now: t, extract=extract, propose=propose, replay=True
            ):
                raise RuntimeError("回放未完成")
            entry = audit._load(db, pk, "replay")
            if not entry or [m["msg_pk"] for m in entry["context"]] != [*background, *turns[: idx + 1]]:
                raise RuntimeError("上下文不完整")
            entry["recorded_ms"] = milliseconds()
            results.append((pk, entry))
        for table in (
            "social_effects",
            "social_windows",
            "social_triage",
            "social_grants",
            "action_runs",
            "timer_jobs",
            "followups",
        ):
            if db.execute(f"SELECT 1 FROM {table}").fetchone():
                raise RuntimeError("隔离回放出现副作用")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("无效的回放引用")
        return results


def publish(db, results):
    """One transaction writes the replay partition only, after re-validating source evidence."""
    with transaction(db):
        for pk, entry in results:
            r = life._input(db, pk)
            refs = entry["context"]
            if (
                not r
                or not r["valid"]
                or not life._current(db, r)
                or entry["version"] != audit.POLICY
                or refs[-1]["msg_pk"] != pk
                or not refs[-1]["current"]
                or refs[-1]["historical"]
                or any("text" in m for m in refs)
                or any(m["redacted"] for m in audit._materialize(db, r, refs))
            ):
                raise ValueError("回放证据发生变化，未发布")
            data = {k: v for k, v in entry.items() if k != "recorded_ms"}
            db.execute(
                """INSERT INTO social_audits (msg_pk,mode,recorded_ms,data) VALUES (?,'replay',?,?)
                ON CONFLICT(mode,msg_pk) DO UPDATE SET recorded_ms=excluded.recorded_ms,data=excluded.data""",
                (pk, entry["recorded_ms"], audit._encode(data)),
            )
