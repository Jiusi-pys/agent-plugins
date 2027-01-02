"""Shared local board projections. Never copy chat bodies to follow-up or log tables."""

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from .archive_schema import TRIAGE_GROUPS
from .followup_rules import RELATIONS, STRANGER_COMPATIBLE, resolve_intake, validate_tags
from .followups import operate, refresh_policy, revise
from .wechat_listener import transaction

EVENTS = {
    "reply_needed": "提问与回复",
    "material_request": "资料交付",
    "plan_confirm": "确认安排",
    "check_in": "报平安",
    "errand_request": "帮忙办事",
}
INBOX_POLICY = {
    "scope": "bound_wechat_single",
    "relation_modes": {tag: resolve_intake({tag}) for tag in RELATIONS},
    "relationship_model": "unordered_set",
    "requires_relation": True,
    "exclusive_tags": {"stranger": {"compatible_with": sorted(STRANGER_COMPATIBLE)}},
    "merge": {
        "subscriptions": "union",
        "tag_wait_ms": "min_non_null",
        "person_overrides": True,
        "deduplicate_by": ["message", "action"],
    },
    "default_mode": "notify_only",
    "analysis_policy": {
        "close": ["family", "partner", "close_friend"],
        "review": ["classmate", "friend"],
        "filter": ["merchant"],
        "archive": ["stranger"],
        "wait_from": "last_inbound",
        "wait_minutes": 5,
    },
    "exclusion_tags": sorted(TRIAGE_GROUPS),
    "exclusion_scope": "any_tag",
    "personal_includes_grant_planning": False,
    "manual_followups_allowed": True,
    "muted": {"preserves_local_analysis": True, "report_allowed": False},
    "modes": {
        "planning": {"analyze": True, "may_report": True, "auto_create": ["reply", "task", "plan"]},
        "notify_only": {
            "analyze": "by_analysis_policy",
            "may_report": "by_analysis_policy",
            "auto_create": [],
        },
        "excluded": {"analyze": False, "may_report": False, "auto_create": []},
    },
}


def inbox_policy(db):
    from . import social_buffer

    if not social_buffer.role_enabled(db):
        return INBOX_POLICY
    return {
        **INBOX_POLICY,
        "modes": {
            key: {
                **value,
                "auto_create": [],
                "analyze": "by_analysis_policy" if key != "excluded" else False,
                "may_report": "authorized_leader" if key != "excluded" else False,
            }
            for key, value in INBOX_POLICY["modes"].items()
        },
        "analysis_policy": {
            "review": ["friend", "classmate"],
            "family": ["family", "partner"],
            "important": ["close_friend"],
            "leader": ["leader"],
            "filter": ["merchant"],
            "archive": ["stranger"],
            "immediate_review": ["family", "partner", "close_friend"],
            "daily_plan_selection": ["family", "partner", "close_friend"],
            "per_message_requires": "leader.create",
            "review_wait_minutes": 5,
            "review_wait_from": "last_inbound",
            "existing_item": "keep_original",
            "automatic_local_plans": False,
            "automatic_send": False,
            "manual_analysis": "on_request_only",
        },
    }


FILTERS = {
    "pending": "f.state='pending'",
    "reply": "f.state='pending' AND f.kind='reply'",
    "task": "f.state='pending' AND f.kind='task'",
    "review": "f.state='pending' AND f.stage!='active'",
    "history": "f.state!='pending'",
    "all": "1",
}
VISIBLE = """FROM followups f JOIN people p USING(person_id)
JOIN accounts a USING(account_id) JOIN chats c ON c.account_id=f.account_id AND c.id=f.chat_id
LEFT JOIN reminder_links r USING(followup_id) WHERE a.network='WeChat' AND c.kind='single'"""
INBOUND = """ FROM messages m JOIN accounts a USING(account_id)
    JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
    LEFT JOIN identities i USING(account_id,sender_id)
    WHERE a.network='WeChat' AND c.kind='single' AND m.is_sender=0 AND m.deleted=0
    AND m.kind NOT IN ('NOTICE','REACTION') AND length(trim(m.sender_id))>0"""
ITEM = """SELECT f.followup_id, f.person_id,f.kind,f.state,f.stage,f.event_id,
    f.opened_ms,f.due_ms,f.wake_ms,f.revision,p.alias,r.sync_state,
    EXISTS(SELECT 1 FROM followup_history h WHERE h.followup_id=f.followup_id
             AND h.revision=1 AND h.reason_code='planned') AS planned,
    EXISTS(SELECT 1 FROM followup_history h WHERE h.followup_id=f.followup_id
             AND h.revision=f.revision AND h.reason_code='merged') AS merged,
    (SELECT substr(m.text,1,72) FROM followup_messages l JOIN messages m USING(msg_pk)
     WHERE l.followup_id=f.followup_id AND l.role='source' AND m.deleted=0
     ORDER BY m.ts LIMIT 1) AS preview """
MESSAGES = "SELECT m.msg_pk,m.ts,m.text,m.is_sender,m.kind"
MERGE_SCOPE = """ AND f.kind='task' AND f.state='pending' AND EXISTS(
    SELECT 1 FROM followups t WHERE t.followup_id=? AND t.followup_id<>f.followup_id
      AND t.kind=f.kind AND t.state=f.state AND t.stage=f.stage AND t.event_id=f.event_id
      AND t.account_id=f.account_id AND t.chat_id=f.chat_id AND t.person_id=f.person_id)"""


def milliseconds():
    return time.time_ns() // 1_000_000


@contextmanager
def connect(path, *, write=False):
    url = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(url, uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if not write:
            db.execute("BEGIN")
        yield db


def positive(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("无效的记录编号")
    return value


def _list(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def _item(row):
    item = dict(row)
    item["merged"] = bool(item["merged"])
    item["planned"] = bool(item["planned"])
    item["reminded"] = item.pop("sync_state") == "simulated" and item["state"] == "pending"
    heading = "本地计划" if item["planned"] else EVENTS.get(item["event_id"], "手动补记")
    preview = item.pop("preview")
    item["title"] = heading + (" · " + preview if preview else "")
    return item


def health(db):
    meta = dict(db.execute("SELECT * FROM meta WHERE key IN ('ws','heartbeat','last_error')"))
    beat = int(meta.get("heartbeat") or 0) * 1000
    online = (
        meta.get("ws") == "online" and 0 <= milliseconds() - beat < 120000 and not meta.get("last_error")
    )
    connected = db.execute(
        "SELECT 1 FROM accounts WHERE network='WeChat' AND error IS NULL LIMIT 1"
    ).fetchone()
    review = db.execute(
        "SELECT count(*) FROM message_work WHERE state='review' OR (state='ready' AND lease_until_ms IS NOT NULL)"
    ).fetchone()[0]
    return {
        "online": bool(online and connected),
        "heartbeat_ms": beat,
        "simulated": True,
        "review_count": review,
    }


def page(db, view="pending", offset=0, limit=100):
    if view not in FILTERS or not 0 <= offset < 2**63 or not 1 <= limit <= 100:
        raise ValueError("无效的分类或页码")
    counts = {
        name: db.execute("SELECT count(*) " + VISIBLE + " AND " + where).fetchone()[0]
        for name, where in FILTERS.items()
    }
    query = (
        ITEM
        + VISIBLE
        + " AND "
        + FILTERS[view]
        + """
        ORDER BY f.state='pending' DESC, f.wake_ms IS NULL, f.wake_ms, f.followup_id DESC LIMIT ? OFFSET ?"""
    )
    items = [_item(row) for row in db.execute(query, (limit, offset))]
    return {"health": health(db), "items": items, "total": counts[view], "counts": counts}


def _person(db, row):
    person = row["person_id"]
    tags = db.execute(
        "SELECT tag_id FROM person_tags WHERE person_id=? ORDER BY tag_id", (person,)
    ).fetchall()
    exceptions = db.execute(
        "SELECT event_id,enabled,wait_ms FROM person_subscriptions WHERE person_id=? ORDER BY event_id",
        (person,),
    ).fetchall()
    info = {
        "person_id": person,
        "alias": row["alias"],
        "muted": bool(row["muted"]),
        "tags": [r[0] for r in tags],
        "wait_minutes": row["wait_ms"] // 60000 if row["wait_ms"] else None,
        "event_wait_ms": {e: w for e, _, w in exceptions if w is not None},
        "include": [e for e, a, _ in exceptions if a],
        "exclude": [e for e, a, _ in exceptions if not a],
    }
    # Optimistic concurrency shared by the main board and the dedicated editor.
    info["rule_version"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
    info["intake_mode"] = resolve_intake(set(info["tags"]))
    info["relations"] = [tag for tag in info["tags"] if tag in RELATIONS]
    return info


def relationships(db):
    """Project only editable relationships. Do not load chat bodies or tasks."""
    # Select a verified incoming identity, never infer a sender from a display name or own messages.
    candidates = _list(
        db,
        """WITH ranked AS (
       SELECT m.msg_pk,m.sender_name AS name,c.title AS chat_title,m.account_id,m.sender_id,i.person_id,
       row_number() OVER(PARTITION BY m.account_id,m.sender_id ORDER BY m.ts DESC,m.msg_pk DESC) rn,
       m.ts """
        + INBOUND
        + """ AND c.active=1)
       SELECT msg_pk,name,chat_title,account_id,sender_id,person_id FROM ranked WHERE rn=1 ORDER BY ts DESC""",
    )
    events = []
    for event_id, name in EVENTS.items():
        waits = dict(
            db.execute(
                "SELECT tag_id, wait_ms FROM tag_subscriptions WHERE event_id=? ORDER BY tag_id",
                (event_id,),
            )
        )
        default = db.execute(
            "SELECT default_wait_ms FROM event_defs WHERE event_id=?", (event_id,)
        ).fetchone()[0]
        events.append(
            {
                "event_id": event_id,
                "name": name,
                "tag_ids": list(waits),
                "actions": _list(
                    db,
                    "SELECT action_id,handler FROM event_actions JOIN actions USING(action_id) "
                    "WHERE event_id=? ORDER BY action_id",
                    (event_id,),
                ),
                "default_wait_ms": default,
                "tag_wait_ms": waits,
            }
        )
    from . import social_buffer

    return {
        "buffer_enabled": social_buffer.enabled(db),
        "role_enabled": social_buffer.role_enabled(db),
        "people": [_person(db, row) for row in db.execute("SELECT * FROM people ORDER BY rowid")],
        "candidates": candidates,
        "tags": [
            {
                **tag,
                "excludes_triage": tag["tag_id"] in TRIAGE_GROUPS,
                "relation_mode": INBOX_POLICY["relation_modes"].get(tag["tag_id"]),
            }
            for tag in _list(db, "SELECT tag_id,name,muted FROM tags ORDER BY rowid")
        ],
        "events": events,
    }


def state(db, view="pending", offset=0):
    payload = page(db, view, offset)
    reminders = []
    for row in db.execute(
        ITEM + VISIBLE + " AND r.sync_state='simulated' AND f.state='pending' ORDER BY f.wake_ms"
    ):
        item = _item(row)
        reminders.append({**item, "ref": f"WX-{item['followup_id']:04d}"})
    return {**payload, **relationships(db), "reminders": reminders}


def detail(db, fid):
    row = db.execute(ITEM + VISIBLE + " AND f.followup_id=?", (positive(fid),)).fetchone()
    if not row:
        raise ValueError("找不到该事项")
    history = _list(
        db,
        "SELECT changed_ms,actor,state,reason_code FROM followup_history "
        "WHERE followup_id=? ORDER BY revision DESC",
        (fid,),
    )
    messages = _list(
        db,
        MESSAGES
        + """,l.role FROM messages m JOIN followup_messages l USING(msg_pk)
        WHERE l.followup_id=? AND m.deleted=0 ORDER BY m.ts,m.msg_pk""",
        (fid,),
    )
    candidates = [
        _item(other)
        for other in db.execute(
            ITEM + VISIBLE + MERGE_SCOPE + " ORDER BY f.opened_ms DESC,f.followup_id DESC", (fid,)
        )
    ]
    return {"item": _item(row), "messages": messages, "history": history, "merge_candidates": candidates}


def recent(db, person, query):
    if not person or len(query) > 256:
        raise ValueError("请选择联系人，搜索词最多 256 字")
    rows = _list(
        db,
        MESSAGES
        + INBOUND
        + """ AND i.person_id=? AND instr(lower(coalesce(m.text,'')),lower(?))>0
        ORDER BY m.ts DESC,m.msg_pk DESC LIMIT 100""",
        (person, query),
    )
    return {"messages": rows}


def _choices(body, key, allowed):
    options = body.get(key, [])
    if not isinstance(options, list) or not all(isinstance(x, str) and x in allowed for x in options):
        raise ValueError("标签或事件不在可选范围")
    return set(options)


def save_person(db, body, now):
    alias = body.get("alias")
    muted = body.get("muted", False)
    if "primary_tag" in body:
        raise ValueError("关系已改为平级多选，请刷新后核对完整标签再保存")
    wait = body.get("wait_minutes")
    if not isinstance(alias, str) or not 1 <= len(alias.strip()) <= 60 or type(muted) is not bool:
        raise ValueError("请填写不超过 60 字的联系人别名")
    if wait is not None and (type(wait) is not int or not 1 <= wait <= 10080):
        raise ValueError("宽限时间为 1 至 10080 分钟")
    available = {t[0] for t in db.execute("SELECT tag_id FROM tags")}
    tags = _choices(body, "tags", available)
    validate_tags(tags)
    include = _choices(body, "include", EVENTS)
    exclude = _choices(body, "exclude", EVENTS)
    if include & exclude:
        raise ValueError("同一事件不能同时开启和关闭")
    values = (alias.strip(), muted, wait * 60000 if wait else None)
    person = body.get("person_id")
    if person:
        if not isinstance(person, str):
            raise ValueError("该联系人不存在")
        row = db.execute("SELECT * FROM people WHERE person_id=?", (person,)).fetchone()
        if row is None:
            raise ValueError("该联系人不存在")
        if body.get("rule_version") != _person(db, row)["rule_version"]:
            raise ValueError("联系人规则已更新，请刷新页面后重新核对")
        db.execute("UPDATE people SET alias=?,muted=?,wait_ms=? WHERE person_id=?", (*values, person))
    else:
        candidate = db.execute(
            "SELECT m.account_id,m.sender_id,i.person_id" + INBOUND + " AND c.active=1 AND m.msg_pk=?",
            (positive(body.get("msg_pk")),),
        ).fetchone()
        if not candidate or candidate["person_id"]:
            raise ValueError("候选人已绑定或不可用，请刷新")
        person = uuid.uuid4().hex
        db.execute(
            "INSERT INTO people(alias,muted,wait_ms,person_id) VALUES(?,?,?,?)", (*values, person)
        )
        db.execute(
            "INSERT INTO identities(account_id,sender_id,person_id,enabled_since_ms) VALUES(?,?,?,?)",
            (*candidate[:2], person, now),
        )
    db.execute("DELETE FROM person_tags WHERE person_id=?", (person,))
    db.executemany(
        "INSERT INTO person_tags(person_id, tag_id) VALUES(?,?)", [(person, t) for t in sorted(tags)]
    )
    # Keep individual event timers when the edited subscription is retained.
    waits = dict(
        db.execute("SELECT event_id,wait_ms FROM person_subscriptions WHERE person_id=?", (person,))
    )
    db.execute("DELETE FROM person_subscriptions WHERE person_id=?", (person,))
    db.executemany(
        "INSERT INTO person_subscriptions(person_id,event_id,enabled,wait_ms) VALUES(?,?,?,?)",
        [(person, e, e in include, waits.get(e)) for e in include | exclude],
    )
    refresh_policy(db, person, now)
    return person


def manual(db, body, now):
    pk = positive(body.get("msg_pk"))
    person, kind, due = body.get("person_id"), body.get("kind"), body.get("due_ms")
    if not isinstance(person, str) or kind not in ("reply", "task"):
        raise ValueError("请指定联系人和事项类型")
    msg = db.execute(
        "SELECT m.account_id,m.chat_id" + INBOUND + " AND m.msg_pk=? AND i.person_id=?", (pk, person)
    ).fetchone()
    if not msg:
        raise ValueError("该条消息不属于此联系人")
    if due is not None and (type(due) is not int or not now < due < 253402214399000):
        raise ValueError("请选择有效的未来时间")
    if db.execute(
        """SELECT 1 FROM followup_messages JOIN followups USING(followup_id)
        WHERE msg_pk=? AND kind=? AND role='source'""",
        (pk, kind),
    ).fetchone():
        raise ValueError("此来源已有同类事项，请查看或重开原事项")
    event = db.execute(
        """SELECT event_id FROM resolved_subscriptions WHERE person_id=?
        ORDER BY event_id='reply_needed' DESC,event_id LIMIT 1""",
        (person,),
    ).fetchone()
    # Explicit additions are independent of automatic intake and never enable a subscription.
    event_id = event[0] if event else "reply_needed"
    fid = db.execute(
        """INSERT INTO followups(account_id,chat_id,person_id,origin_key,event_id,kind,opened_ms,due_ms)
        VALUES(?,?,?,?,?,?,?,?)""",
        (*msg, person, f"manual:{pk}:{kind}", event_id, kind, now, due),
    ).lastrowid
    db.execute("INSERT INTO followup_messages(followup_id,msg_pk) VALUES(?,?)", (fid, pk))
    db.execute("INSERT INTO followup_history VALUES(?,1,'pending','manual',?,'user')", (fid, now))
    return fid


def _correct(db, body, fid, revision, now):
    """Correct two task references inside the board's transaction, never copy message bodies."""
    target = db.execute(
        "SELECT f.* "
        + VISIBLE
        + " AND f.followup_id=? AND f.revision=? AND f.state='pending' AND f.kind='task'",
        (fid, revision),
    ).fetchone()
    if not target:
        raise ValueError("只能修改未完成的行动，请刷新后重试")
    if body["op"] == "merge":
        other = positive(body.get("other_id"))
        version = positive(body.get("other_revision"))
        if not db.execute(
            "SELECT 1 " + VISIBLE + MERGE_SCOPE + " AND f.followup_id=? AND f.revision=?",
            (fid, other, version),
        ).fetchone():
            raise ValueError("合并要求同一私聊、同一联系人、同类且同阶段的未完成行动，请刷新后重试")
        # Preserve the retired item's references for audit. On overlaps keep
        # source ahead of reply and reply ahead of supplemental evidence.
        db.execute(
            """INSERT INTO followup_messages(followup_id,msg_pk,role)
               SELECT ?,msg_pk,role FROM followup_messages WHERE followup_id=?
               ON CONFLICT(followup_id,msg_pk) DO UPDATE SET role=excluded.role
               WHERE excluded.role='source' OR followup_messages.role='evidence'""",
            (fid, other),
        )
        revise(db, other, version, now, "merged", actor="user", state="dismissed")
        revise(db, fid, revision, now, "merge", actor="user", state="pending")
        return fid

    pk = positive(body.get("msg_pk"))
    sources = {
        row[0]
        for row in db.execute(
            "SELECT m.msg_pk"
            + INBOUND
            + """ AND i.person_id=? AND m.msg_pk IN (
            SELECT l.msg_pk FROM followup_messages l WHERE l.followup_id=?
            AND l.role='source')""",
            (target["person_id"], fid),
        )
    }
    if pk not in sources or len(sources) < 2:
        raise ValueError("请选择一条未撤回的来源来信，并至少保留一条来源")
    child = db.execute(
        """INSERT INTO followups(account_id,chat_id,person_id,event_id,kind,origin_key,opened_ms,stage)
           SELECT account_id,chat_id,person_id,event_id,'task',?,?,'review'
           FROM followups WHERE followup_id=?""",
        (f"split:{fid}:{revision}:{pk}", now, fid),
    ).lastrowid
    # Only the selected source moves. Existing replies and supplementary
    # evidence remain with the original action and cannot confirm the child.
    db.execute(
        "UPDATE followup_messages SET followup_id=? WHERE followup_id=? AND msg_pk=?",
        (child, fid, pk),
    )
    db.execute("INSERT INTO followup_history VALUES(?,1,'pending','split_from',?,'user')", (child, now))
    revise(db, fid, revision, now, "split", actor="user", state="pending")
    return child


def change(db, body):
    with transaction(db):
        return apply_change(db, body, milliseconds())


def apply_change(db, body, now):
    """Apply an editor operation inside the caller's existing transaction."""
    if not db.in_transaction:
        raise RuntimeError("An active transaction is required")
    if not isinstance(body, dict) or body.get("op") not in (
        "person",
        "manual",
        "done",
        "dismiss",
        "reopen",
        "accept",
        "snooze",
        "reschedule",
        "merge",
        "split",
    ):
        raise ValueError("请求格式不正确")
    op = body.get("op")
    if op == "person":
        return {"ok": True, "person_id": save_person(db, body, now)}
    if op == "manual":
        return {"ok": True, "followup_id": manual(db, body, now)}
    fid = positive(body.get("followup_id"))
    if not db.execute("SELECT 1 " + VISIBLE + " AND f.followup_id=?", (fid,)).fetchone():
        raise ValueError("找不到该事项")
    revision = positive(body.get("revision"))
    if op in ("merge", "split"):
        return {"ok": True, "followup_id": _correct(db, body, fid, revision, now)}
    operate(db, fid, revision, op, now, body.get("due_ms"))
    return {"ok": True, "followup_id": fid}
