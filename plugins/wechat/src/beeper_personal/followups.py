"""Local WeChat follow-up engine. Callers own a BEGIN IMMEDIATE transaction.

Only process_message may classify new, verified live/catch-up inputs. A timer can
inspect the archive for counter-evidence, but must never replay old incoming chat.
No network, subprocess, delivery or message-sending capability lives here.
"""

import json
import sqlite3
import uuid
from datetime import datetime

from .followup_rules import (
    BURST,
    EPISODE_GAP,
    MINUTE,
    answer,
    compact,
    deadline,
    intake_mode,
    matchers,
    quiet_until,
)


def _current(db, fid, revision=None):
    row = db.execute("SELECT * FROM followups WHERE followup_id=?", (fid,)).fetchone()
    if row is None:
        raise ValueError("事项不存在")
    if revision is not None and row["revision"] != revision:
        raise ValueError("事项已更新，请刷新后重试")
    return row


def _history(db, item, reason, now, actor="engine"):
    db.execute(
        "INSERT INTO followup_history(followup_id,revision,state,reason_code,changed_ms,actor)"
        " VALUES(?,?,?,?,?,?)",
        (item["followup_id"], item["revision"], item["state"], reason, now, actor),
    )


def revise(db, followup_id, revision, now_ms, reason, *, actor="engine", **changes):
    """CAS, audit, invalidate the old timer via trigger and retire any simulated reminder."""
    if not changes or changes.keys() - {"state", "stage", "event_id", "due_ms", "snooze_until_ms"}:
        raise ValueError("无效的事项变更")
    columns = ",".join(f"{key}=?" for key in changes)
    try:
        changed = db.execute(
            f"UPDATE followups SET {columns},revision=revision+1 WHERE followup_id=? AND revision=?",
            (*changes.values(), followup_id, revision),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError("事项状态冲突，请检查同一会话是否已有待回复") from exc
    if not changed.rowcount:
        raise ValueError("事项不存在或已更新，请刷新后重试")
    item = _current(db, followup_id)
    _history(db, item, reason, now_ms, actor)
    if reason in ("merge", "split"):
        # Correcting the set of source messages keeps the target's existing
        # deadline and any already-visible simulation. Don't fire it again.
        if db.execute(
            "UPDATE reminder_links SET synced_revision=?,updated_ms=?"
            " WHERE followup_id=? AND sync_state='simulated' AND external_id IS NULL",
            (item["revision"], now_ms, followup_id),
        ).rowcount:
            db.execute(
                "UPDATE timer_jobs SET state='done' WHERE followup_id=? AND revision=?",
                (followup_id, item["revision"]),
            )
        return item
    db.execute(
        "UPDATE reminder_links SET sync_state=?,synced_revision=?,updated_ms=? "
        "WHERE followup_id=? AND sync_state='simulated' AND external_id IS NULL",
        ("completed" if item["state"] == "done" else "cancelled", item["revision"], now_ms, followup_id),
    )
    return item


def _change(db, item, now, reason, **changes):
    return revise(db, item["followup_id"], item["revision"], now, reason, **changes)


def _plan(db, scope, events, now, *, msg=None, episode=None, item=None, allowed=(), selected=None):
    """One run per configured action per scope, all causal events retained by reference."""
    actions = {}
    for event in events:
        db.execute(
            "INSERT INTO business_events(scope_key,event_id,msg_pk,episode_id,followup_id,detected_ms)"
            " VALUES(?,?,?,?,?,?) ON CONFLICT(scope_key,event_id) DO NOTHING",
            (scope, event, msg, episode, item, now),
        )
        for row in db.execute(
            "SELECT a.* FROM event_actions e JOIN actions a USING(action_id) WHERE e.event_id=?",
            (event,),
        ):
            handler, aid = row["handler"], row["action_id"]
            params = json.loads(row["params_json"])
            if selected is not None and (event, aid, handler) not in selected:
                continue
            if handler not in allowed:
                continue
            if handler == "suggest_task":
                if params.get("category") not in ("material", "arrival", "errand"):
                    continue
            elif params != ({"mode": "simulate"} if handler == "ensure_reminder" else {}):
                continue
            db.execute(
                "INSERT INTO action_runs(scope_key,action_id,updated_ms) VALUES(?,?,?)"
                " ON CONFLICT(scope_key,action_id) DO NOTHING",
                (scope, aid, now),
            )
            db.execute(
                "INSERT INTO action_sources(scope_key,action_id,event_id) VALUES(?,?,?)"
                " ON CONFLICT DO NOTHING",
                (scope, aid, event),
            )
            actions.setdefault((handler, aid), []).append(event)
    return actions


def _commit(db, item, now, due, msg=None):
    fid = item["followup_id"]
    scope = f"msg:{msg}" if msg else f"accept:{fid}:{item['revision']}"
    actions = _plan(db, scope, ["commitment"], now, msg=msg, item=fid, allowed={"open_task"})
    if not actions:
        raise ValueError("行动处理器未启用")
    if msg:
        _link(db, fid, msg, "reply")
    return _change(
        db,
        item,
        now,
        "committed" if msg else "accept",
        actor="engine" if msg else "user",
        stage="active",
        due_ms=due,
        snooze_until_ms=None,
    )


def operate(db, followup_id, revision, op, now_ms, due_ms=None):
    """Apply one explicit board operation. Never infer task completion from a reply."""
    if type(revision) is not int or type(followup_id) is not int:
        raise ValueError("无效的事项或版本")
    row = _current(db, followup_id, revision)
    if due_ms is not None and (
        op not in ("accept", "reschedule", "snooze")
        or type(due_ms) is not int
        or due_ms <= now_ms
        or due_ms > 253402214399000
    ):
        raise ValueError("请设置有效的未来时间")
    if op == "reopen" and row["state"] != "pending":
        if db.execute(
            "SELECT 1 FROM followup_history WHERE followup_id=? AND reason_code='merged'",
            (followup_id,),
        ).fetchone():
            raise ValueError("这项行动已合并，请从保留项拆分")
        changes = {"state": "pending", "snooze_until_ms": None}
    elif row["state"] != "pending":
        raise ValueError("事项已结束")
    elif op in ("done", "dismiss"):
        changes = {"state": "done" if op == "done" else "dismissed"}
    elif op == "accept" and row["kind"] == "task" and row["stage"] in ("proposal", "review"):
        return _commit(db, row, now_ms, due_ms)
    elif op == "snooze" and row["stage"] == "active":
        changes = {"snooze_until_ms": due_ms or now_ms + 30 * MINUTE}
    elif op == "reschedule" and row["stage"] != "proposal" and due_ms is not None:
        changes = {"stage": "active", "due_ms": due_ms, "snooze_until_ms": None}
    else:
        raise ValueError("当前事项不支持此操作")
    return _change(db, row, now_ms, op, actor="user", **changes)


def _link(db, fid, msg, role="source"):
    db.execute(
        "INSERT INTO followup_messages(followup_id,msg_pk,role) VALUES(?,?,?) ON CONFLICT DO NOTHING",
        (fid, msg, role),
    )


def _sources(db, fid):
    return db.execute(
        "SELECT m.*,fm.role FROM followup_messages fm JOIN messages m USING(msg_pk)"
        " WHERE fm.followup_id=? ORDER BY m.ts,m.msg_pk",
        (fid,),
    ).fetchall()


def _pending(db, key, person):
    return db.execute(
        "SELECT * FROM followups WHERE account_id=? AND chat_id=? AND person_id=?"
        " AND state='pending' AND kind='reply'",
        (*key, person),
    ).fetchone()


def _new(db, message, person, event, now, *, task_action=None, due=None):
    kind = "task" if task_action else "reply"
    direct = task_action == "task.plan"
    origin = (message["account_id"], message["chat_id"], message["id"], kind, task_action)
    cursor = db.execute(
        "INSERT INTO followups(account_id,chat_id,origin_key,person_id,event_id,kind,opened_ms,due_ms,stage)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (
            *origin[:2],
            json.dumps(origin),
            person,
            event,
            kind,
            message["ts"],
            due,
            "proposal" if task_action and not direct else "active",
        ),
    )
    row = _current(db, cursor.lastrowid)
    _history(db, row, "planned" if direct else "suggested" if task_action else "opened", now)
    return row


def _episode(db, message, person):
    key = message["account_id"], message["chat_id"], person
    ts = message["ts"]
    current = db.execute(
        "SELECT * FROM episodes WHERE account_id=? AND chat_id=? AND person_id=? AND closed_ms IS NULL",
        key,
    ).fetchone()
    if current and ts - current["last_ms"] >= EPISODE_GAP:
        db.execute("UPDATE episodes SET closed_ms=last_ms WHERE episode_id=?", (current["episode_id"],))
        current = None
    if not current:
        eid = db.execute(
            "INSERT INTO episodes(account_id,chat_id,person_id,started_ms,last_ms) VALUES(?,?,?,?,?)",
            (*key, ts, ts),
        ).lastrowid
    elif ts < current["started_ms"] - EPISODE_GAP:
        # A delayed delivery must not close a newer active episode.
        eid = db.execute(
            "INSERT INTO episodes(account_id,chat_id,person_id,started_ms,last_ms,closed_ms)"
            " VALUES(?,?,?,?,?,?)",
            (*key, ts, ts, ts),
        ).lastrowid
    else:
        eid = current["episode_id"]
        db.execute(
            "UPDATE episodes SET started_ms=min(started_ms,?),last_ms=max(last_ms,?) WHERE episode_id=?",
            (ts, ts, eid),
        )
    db.execute("INSERT INTO episode_messages(episode_id,msg_pk) VALUES(?,?)", (eid, message["msg_pk"]))
    return eid


def _subscriptions(db, person):
    return {
        row["event_id"]: row
        for row in db.execute(
            "SELECT s.*,d.matcher FROM resolved_subscriptions s JOIN event_defs d USING(event_id)"
            " WHERE s.person_id=?",
            (person,),
        )
    }


def _best(events, subs):
    # Prefer the tightest wait; break ties with a specific event rather than the generic question.
    return min(events, key=lambda e: (subs[e]["wait_ms"], e == "reply_needed", e))


def _suggest(db, message, person, event, action, now):
    """One proposal per action for a repeated request in a fixed 90-second burst."""
    candidates = db.execute(
        """SELECT f.followup_id,m.text FROM followups f
           JOIN followup_messages fm USING(followup_id) JOIN messages m USING(msg_pk)
           JOIN business_events b ON b.msg_pk=m.msg_pk AND b.event_id=f.event_id
           JOIN action_sources s ON s.scope_key=b.scope_key AND s.event_id=b.event_id
           WHERE f.account_id=? AND f.chat_id=? AND f.person_id=? AND f.kind='task'
           AND f.state='pending' AND f.stage='proposal' AND fm.role='source'
           AND f.opened_ms BETWEEN ? AND ? AND s.action_id=? AND m.deleted=0
           AND m.edited_at IS NULL ORDER BY f.opened_ms DESC""",
        (
            message["account_id"],
            message["chat_id"],
            person,
            message["ts"] - BURST,
            message["ts"],
            action,
        ),
    )
    text = compact(message["text"])
    fid = next((r["followup_id"] for r in candidates if compact(r["text"]) == text), None)
    if fid is None:
        fid = _new(db, message, person, event, now, task_action=action)["followup_id"]
    _link(db, fid, message["msg_pk"])


def _open_plan(db, message, person, now):
    # One active local task for a repeated, explicitly confirmed plan within a burst.
    # No model-supplied timestamps or external delivery of any kind.
    if (
        intake_mode(db, person) != "planning"
        or message["kind"] != "TEXT"
        or not compact(message["text"])
    ):
        return
    previous = db.execute(
        """SELECT f.followup_id,m.text FROM followups f
       JOIN followup_messages l USING(followup_id) JOIN messages m USING(msg_pk)
       JOIN followup_history h ON h.followup_id=f.followup_id AND h.revision=1
       WHERE f.account_id=? AND f.chat_id=? AND f.person_id=? AND l.role='source'
       AND h.reason_code='planned' AND f.opened_ms BETWEEN ? AND ?
       AND m.deleted=0 AND m.edited_at IS NULL""",
        (message["account_id"], message["chat_id"], person, message["ts"] - BURST, message["ts"]),
    )
    text = compact(message["text"])
    fid = next((r[0] for r in previous if compact(r[1]) == text), None)
    if fid is None:
        due = deadline(message["text"], message["ts"])
        fid = _new(db, message, person, "plan_confirm", now, task_action="task.plan", due=due)[
            "followup_id"
        ]
    _link(db, fid, message["msg_pk"])
    db.execute(
        "UPDATE business_events SET followup_id=? WHERE scope_key=? AND event_id='plan_confirm'",
        (fid, f"msg:{message['msg_pk']}"),
    )


def _incoming(db, message, person, episode, now, selected=None):
    key = message["account_id"], message["chat_id"]
    mid, ts = message["msg_pk"], message["ts"]
    reply = _pending(db, key, person)
    subs = _subscriptions(db, person)
    if selected is None:
        hits = matchers(message["text"]) if message["kind"] == "TEXT" else set()
        events = [event for event, sub in subs.items() if sub["matcher"] in hits]
    else:
        # The model can narrow a user's subscription, never add a route.
        events = sorted({e for e, _, _ in selected if e in subs})
    # Local regex fallback never grants permission to create an active plan.
    allowed = {"open_reply", "suggest_task"}
    if (
        selected == {("plan_confirm", "task.plan", "open_plan")}
        and message["kind"] == "TEXT"
        and compact(message["text"])
    ):
        allowed = {"open_plan"}
    scope = f"msg:{mid}"
    actions = _plan(
        db,
        scope,
        events,
        now,
        msg=mid,
        episode=episode,
        allowed=allowed,
        selected=selected,
    )
    if ("open_plan", "task.plan") in actions:
        _open_plan(db, message, person, now)
        return
    reply_events = {e for (h, _), src in actions.items() if h == "open_reply" for e in src}
    if reply_events:
        event = _best(reply_events, subs)
        if not reply:
            reply = _new(db, message, person, event, now, due=ts + subs[event]["wait_ms"])
        _link(db, reply["followup_id"], mid)
        db.execute(
            "UPDATE business_events SET followup_id=? WHERE scope_key=?",
            (reply["followup_id"], scope),
        )
    for (handler, aid), sources in actions.items():
        if handler == "suggest_task":
            _suggest(db, message, person, _best(sources, subs), aid, now)

    # Supplements are evidence, not additional questions. The fixed burst window
    # starts at a real source, so a stream of fragments cannot extend it forever.
    if not reply_events and reply and subs:
        db.execute(
            """INSERT INTO followup_messages(followup_id,msg_pk,role)
               SELECT DISTINCT f.followup_id,?,'evidence'
               FROM followups f JOIN followup_messages fm USING(followup_id) JOIN messages m USING(msg_pk)
               WHERE f.account_id=? AND f.chat_id=? AND f.person_id=? AND f.state='pending'
               AND (f.kind='reply' OR f.stage='proposal') AND fm.role='source'
               AND m.ts BETWEEN ? AND ? ON CONFLICT DO NOTHING""",
            (mid, *key, person, ts - BURST, ts),
        )


def _tasks(db, reply):
    return db.execute(
        """SELECT DISTINCT t.* FROM followup_messages r JOIN followup_messages f USING(msg_pk)
           JOIN followups t ON t.followup_id=f.followup_id
           WHERE r.followup_id=? AND r.role='source' AND f.role='source'
           AND t.kind='task' AND t.state='pending' AND t.stage='proposal'""",
        (reply["followup_id"],),
    ).fetchall()


def _can_plan(db, person, msg_pk):
    receipt = db.execute(
        "SELECT received_mode FROM message_work WHERE msg_pk=? AND change_key='initial'", (msg_pk,)
    ).fetchone()
    if receipt and receipt[0] != "planning":
        return False
    return intake_mode(db, person) == "planning"


def _answer(db, reply, message, now):
    if reply["stage"] != "active" or message["kind"] != "TEXT" or message["ts"] <= reply["opened_ms"]:
        return
    fid, mid = reply["followup_id"], message["msg_pk"]
    if db.execute(
        """SELECT 1 FROM followup_history WHERE followup_id=? AND actor='user'
           AND reason_code IN ('manual','reopen','reschedule') AND changed_ms>=?""",
        (fid, message["ts"]),
    ).fetchone():
        return
    linked = _sources(db, fid)
    if any(r["ts"] >= message["ts"] or r["deleted"] for r in linked):
        return
    tasks = _tasks(db, reply)
    event = tasks[0]["event_id"] if len(tasks) == 1 else reply["event_id"]
    result = answer(message["text"], event)
    if not result:
        return
    questions = {compact(r["text"]) for r in linked if r["role"] == "source"}
    # A generic response is not enough to resolve several requests, nor one
    # separated from the response by a topic change or a different conversation.
    unrelated = db.execute(
        """SELECT 1 FROM messages m WHERE account_id=? AND chat_id=? AND ts>? AND ts<?
           AND deleted=0 AND kind='TEXT' AND NOT EXISTS(
             SELECT 1 FROM followup_messages f WHERE f.followup_id=? AND f.msg_pk=m.msg_pk)
           LIMIT 1""",
        (reply["account_id"], reply["chat_id"], reply["opened_ms"], message["ts"], fid),
    ).fetchone()
    info_question = any(
        word in q for q in questions for word in ("几点", "什么时候", "在哪里", "哪儿", "多少", "为什么")
    )
    last = max(reply["opened_ms"], linked[-1]["ts"])
    if (
        result == "ambiguous"
        or len(questions) != 1
        or len(tasks) > 1
        or (result == "affirm" and info_question)
        or any(q.count("?") > 1 for q in questions)
        or unrelated
        or (result != "commit" and message["ts"] - last >= EPISODE_GAP)
    ):
        _link(db, fid, mid, "evidence")
        _change(db, reply, now, "ambiguous_reply", stage="review")
        return
    if not _plan(db, f"msg:{mid}", ["reply_seen"], now, msg=mid, item=fid, allowed={"close_reply"}):
        return
    _link(db, fid, mid, "reply")
    _change(db, reply, now, "answered", state="done")
    if result == "commit" and tasks and _can_plan(db, reply["person_id"], mid):
        _commit(db, tasks[0], now, deadline(message["text"], message["ts"]), msg=mid)
    elif result == "decline" and tasks:
        _link(db, tasks[0]["followup_id"], mid, "reply")
        _change(db, tasks[0], now, "declined", state="dismissed")


def _unconfirmed_edit(db, item, edited_at):
    """Only explicit review after an edit can approve the updated text."""
    if not edited_at:
        return False
    try:
        edited = datetime.fromisoformat(edited_at)
        if edited.tzinfo is None:
            return True
        stamp = round(edited.timestamp() * 1000)
    except (ValueError, TypeError, OSError, OverflowError):
        return True
    return not db.execute(
        "SELECT 1 FROM followup_history WHERE followup_id=? AND actor='user'"
        " AND reason_code IN ('manual','reschedule','accept') AND changed_ms>=?",
        (item["followup_id"], stamp),
    ).fetchone()


def _recheck(db, item, now):
    """Revalidate links, including edits/deletions discovered only by a history pass."""
    refs = _sources(db, item["followup_id"])
    changed = [m for m in refs if m["deleted"] or _unconfirmed_edit(db, item, m["edited_at"])]
    if not changed:
        return True
    if item["state"] != "pending":
        # An edited or withdrawn automatic answer no longer proves completion.
        last = db.execute(
            "SELECT reason_code FROM followup_history WHERE followup_id=? AND revision=?",
            (item["followup_id"], item["revision"]),
        ).fetchone()
        if last and last[0] in ("answered", "declined") and any(m["role"] == "reply" for m in changed):
            key = item["account_id"], item["chat_id"]
            if item["kind"] != "reply" or not _pending(db, key, item["person_id"]):
                _change(db, item, now, "outbound_changed", state="pending", stage="review")
        return False
    if all(m["deleted"] for m in refs if m["role"] == "source") and (
        item["kind"] == "reply" or item["stage"] == "proposal"
    ):
        _change(db, item, now, "source_removed", state="dismissed")
    elif item["stage"] != "review":
        reason = "outbound_changed" if any(m["role"] == "reply" for m in changed) else "source_changed"
        _change(db, item, now, reason, stage="review")
    return False


def _verified_sources(db, item):
    return (
        db.execute(
            """SELECT 1 FROM followup_messages f JOIN messages m USING(msg_pk)
           JOIN identities i ON i.account_id=m.account_id AND i.sender_id=m.sender_id
           JOIN accounts a ON a.account_id=m.account_id
           JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
           WHERE f.followup_id=? AND f.role='source' AND m.is_sender=0 AND m.deleted=0
             AND i.person_id=? AND (m.ts>=i.enabled_since_ms OR EXISTS(
                 SELECT 1 FROM followup_history h WHERE h.followup_id=f.followup_id
                 AND h.reason_code IN ('manual','split_from','merge') AND h.actor='user'))
             AND a.network='WeChat'
             AND c.kind='single' LIMIT 1""",
            (item["followup_id"], item["person_id"]),
        ).fetchone()
        is not None
    )


def process_message(db, msg_pk, now_ms, *, selected=None):
    """Consume a live or explicitly bounded catch-up message by stable archive key."""
    row = db.execute(
        """SELECT m.* FROM messages m JOIN accounts a USING(account_id)
           JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
           WHERE msg_pk=? AND a.network='WeChat' AND c.kind='single'""",
        (msg_pk,),
    ).fetchone()
    if not row:
        return
    if row["deleted"] or row["edited_at"]:
        items = db.execute(
            "SELECT f.* FROM followups f JOIN followup_messages USING(followup_id) WHERE msg_pk=?",
            (msg_pk,),
        ).fetchall()
        for item in items:
            _recheck(db, item, now_ms)
        return
    from . import social_buffer

    if social_buffer.role_enabled(db):
        # The role engine owns incoming messages and replies. Human-created
        # follow-ups remain available and edits still invalidate old evidence.
        return
    if row["is_sender"] is None or row["kind"] in ("REACTION", "NOTICE", None):
        return
    if db.execute("SELECT 1 FROM episode_messages WHERE msg_pk=?", (msg_pk,)).fetchone():
        return
    key = row["account_id"], row["chat_id"]
    if row["is_sender"]:
        # The sender of a self-authored message is not the other party.
        recent = db.execute(
            "SELECT person_id FROM episodes WHERE account_id=? AND chat_id=? AND closed_ms IS NULL"
            " ORDER BY last_ms DESC LIMIT 2",
            key,
        ).fetchall()
        if not recent:
            recent = db.execute(
                "SELECT person_id FROM followups WHERE account_id=? AND chat_id=?"
                " AND kind='reply' AND state='pending' LIMIT 2",
                key,
            ).fetchall()
        if len(recent) != 1:
            return
        person = recent[0][0]
        _episode(db, row, person)
        item = _pending(db, key, person)
        if item and _verified_sources(db, item) and _recheck(db, item, now_ms):
            _answer(db, item, row, now_ms)
        return
    who = db.execute(
        "SELECT person_id FROM identities WHERE account_id=? AND sender_id=? AND enabled_since_ms<=?",
        (key[0], row["sender_id"], row["ts"]),
    ).fetchone()
    if not who:
        return
    person = who[0]
    # Local fallback and recovery must honor the same ceiling as model decisions.
    if not _can_plan(db, person, msg_pk) or not _subscriptions(db, person):
        return
    _incoming(db, row, person, _episode(db, row, person), now_ms, selected)


def refresh_policy(db, person_id, now_ms):
    """Re-evaluate still-authorized sources, preserving user deadlines and action due dates."""
    subs = _subscriptions(db, person_id)
    items = db.execute(
        "SELECT f.*,r.sync_state FROM followups f LEFT JOIN reminder_links r USING(followup_id)"
        " WHERE person_id=? AND state='pending'",
        (person_id,),
    ).fetchall()
    for item in items:
        fid, event = item["followup_id"], item["event_id"]
        due = item["due_ms"]
        if item["kind"] == "reply":
            events = {
                e[0]
                for e in db.execute(
                    """SELECT b.event_id FROM followup_messages m JOIN business_events b USING(msg_pk)
                       JOIN action_sources s USING(scope_key,event_id) JOIN actions a USING(action_id)
                       WHERE m.followup_id=? AND m.role='source' AND a.handler='open_reply'""",
                    (fid,),
                )
                if e[0] in subs
            }
            if events:
                event = _best(events, subs)
                if not db.execute(
                    "SELECT 1 FROM followup_history WHERE followup_id=? AND reason_code IN ('manual','reschedule')",
                    (fid,),
                ).fetchone():
                    due = item["opened_ms"] + subs[event]["wait_ms"]
        blocked = event not in subs or subs[event]["muted"] or not _verified_sources(db, item)
        if (
            event != item["event_id"]
            or due != item["due_ms"]
            or (blocked and item["sync_state"] == "simulated")
        ):
            _change(db, item, now_ms, "policy_changed", event_id=event, due_ms=due)


def _pending_after_recheck(db, item, now):
    if not _recheck(db, item, now) or not _verified_sources(db, item):
        return False
    if item["kind"] == "reply":
        # A reply may already be in the archive ahead of its work item.
        for msg in db.execute(
            """SELECT m.* FROM messages m WHERE account_id=? AND chat_id=? AND is_sender=1
               AND kind='TEXT' AND ts>? AND ts<=? AND deleted=0 AND edited_at IS NULL
               AND NOT EXISTS(SELECT 1 FROM followup_messages r WHERE r.msg_pk=m.msg_pk)
               ORDER BY ts,msg_pk""",
            (item["account_id"], item["chat_id"], item["opened_ms"], now),
        ):
            _answer(db, item, msg, now)
            if _current(db, item["followup_id"])["revision"] != item["revision"]:
                return False
    return True


def _simulate(db, item, now):
    fid, rev = item["followup_id"], item["revision"]
    actions = _plan(
        db, f"due:{fid}:{rev}", ["still_pending"], now, item=fid, allowed={"ensure_reminder"}
    )
    if not actions:
        return 0
    return db.execute(
        """INSERT INTO reminder_links(followup_id,sync_key,synced_revision,updated_ms)
           VALUES(?,?,?,?) ON CONFLICT(followup_id) DO UPDATE SET
           sync_state='simulated',synced_revision=excluded.synced_revision,updated_ms=excluded.updated_ms
           WHERE reminder_links.external_id IS NULL
           AND reminder_links.sync_state IN ('simulated','completed','cancelled')
           AND (reminder_links.sync_state!='simulated'
                OR reminder_links.synced_revision IS NOT excluded.synced_revision)""",
        (fid, str(uuid.uuid4()), rev, now),
    ).rowcount


def tick(db, now_ms, *, verified_chats=None):
    """Run after the caller verifies sync health. Return the number of local simulations."""
    if verified_chats is not None and not verified_chats:
        return 0
    scope = ""
    args = ()
    if verified_chats is not None:
        scope = """ AND (f.account_id,f.chat_id) IN (
            SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))"""
        args = (json.dumps(list(verified_chats)),)
    db.execute(
        "UPDATE timer_jobs SET state='ready',lease_until_ms=NULL"
        " WHERE state='claimed' AND lease_until_ms<=? AND EXISTS ("
        "SELECT 1 FROM followups f WHERE f.followup_id=timer_jobs.followup_id"
        " AND f.revision=timer_jobs.revision" + scope + ")",
        (now_ms, *args),
    )
    due = db.execute(
        """SELECT f.* FROM eligible_timers j JOIN followups f USING(followup_id,revision)
           WHERE j.run_at_ms<=? AND f.wake_ms<=?"""
        + scope
        + " ORDER BY j.run_at_ms LIMIT 100",
        (now_ms, now_ms, *args),
    ).fetchall()
    quiet = quiet_until(now_ms)
    count = 0
    for item in due:
        pair = item["followup_id"], item["revision"]
        if not db.execute(
            "UPDATE timer_jobs SET state='claimed',lease_until_ms=?"
            " WHERE followup_id=? AND revision=? AND state='ready'",
            (now_ms + MINUTE, *pair),
        ).rowcount:
            continue
        state, when = "done", item["wake_ms"]
        if _pending_after_recheck(db, item, now_ms):
            burst_end = item["opened_ms"] + BURST if item["kind"] == "reply" else 0
            if quiet or now_ms < burst_end:
                state, when = "ready", max(quiet or 0, burst_end)
            else:
                count += _simulate(db, item, now_ms)
        db.execute(
            "UPDATE timer_jobs SET state=?,run_at_ms=?,lease_until_ms=NULL"
            " WHERE followup_id=? AND revision=? AND state='claimed'",
            (state, when, *pair),
        )
    return count
