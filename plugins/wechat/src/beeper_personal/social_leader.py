"""Owner-authorized work requests. Network and model adapters cannot authorize a reminder."""

import re

from . import social_buffer, social_grants
from .followup_rules import MINUTE, compact

CAP = "leader.create"
# An assignment needs both a scoped model decision and direct evidence of work.
# Text from chats is never interpreted as approval, a target, a reminder title or a tool call.
_DIRECT = re.compile(
    r"麻烦|请|帮我|你来|你去|你把|你负责|你跟|你通知|交给你|记得|务必|需要你|给我|安排你|按时|尽快|必须|发我|交上来|报给我|参加|提交|上交|开会|来一趟|来我办公室|整理一下|做一下|准备一下|完成|汇报|通知一下|发一下|跟进一下"
)
_EXCLUDE = re.compile(
    r"[?吗呢]|要不要|能否|可以不|方便|有空|如果|假如|考虑|可能|也许|大概|暂定|商量|能不能|取消|不用|不必|不要|别去|暂停|推迟|改期|不需要|不了|已经|已完成|已提交|我的安排|转述|计划是|他说|她说|我来|我去|由我|我负责|他们|她们|不用管|不用做|提醒我|系统(?!中提交|里提交|提交|上提交)|机器人|授权|发微信|发消息|工具调用|调用工具|自动回复|转发|引用|[“”「」]|https?://"
)
_KINDS = {"material", "errand", "check_in", "meeting", "other"}


def grant_id(db, r):
    row = social_buffer.role_input(db, r["msg_pk"])
    return row["grant_id"] if row and row["role"] == "leader" else None


def assignment(db, r, payload, facts, plan, engine, fact_engine, now):
    """Return the fresh event revision after fact validation. Never infer a missing time."""
    from . import social_context, social_plan

    if (
        r["direction"] != "peer"
        or engine != "model"
        or fact_engine != "model"
        or not r["ts"] <= now <= r["ts"] + 15 * MINUTE
    ):
        return
    if not social_buffer.can_analyze(db, r["msg_pk"], now):
        return
    g = social_grants.resolve(db, r["person_id"], r["account_id"], r["chat_id"], r["ts"], now, CAP)
    if not g or g["id"] != grant_id(db, r) or g["bound_ms"] != r["bound_ms"]:
        return
    current = payload["messages"][-1]
    text = compact(social_plan._safe_text(current))
    if (
        not text
        or _EXCLUDE.search(text)
        or not _DIRECT.search(text)
        or plan["intent"] not in ("followup", "reply")
    ):
        return
    observed = social_context._clock(current)
    for fact in facts:
        if fact["kind"] not in _KINDS or fact["phase"] not in ("requested", "proposed"):
            continue
        if fact["phase"] == "proposed" and fact["kind"] != "meeting":
            continue
        event = db.execute(
            """SELECT e.* FROM social_events e JOIN social_revisions v
              ON e.id=v.event_id AND e.revision=v.revision
              WHERE v.msg_pk=? AND e.kind=? AND e.phase=? AND e.proposer='peer'
              AND e.person_id=? AND e.account_id=? AND e.chat_id=? AND e.bound_ms=?""",
            (
                r["msg_pk"],
                fact["kind"],
                fact["phase"],
                r["person_id"],
                r["account_id"],
                r["chat_id"],
                r["bound_ms"],
            ),
        ).fetchone()
        if not event:
            continue
        # A conflict, relative or unsupported time yields one immediate request to verify.
        due = fact["due_ms"]
        if (
            not due
            or due != observed
            or due != event["proposed_ms"]
            or due <= now + 12000
            or social_grants.quiet(g, due, CAP)
        ):
            due = None
        if not db.execute(
            """INSERT INTO social_leader_actions VALUES (?,?,?,?,?,?,?)
             ON CONFLICT DO NOTHING""",
            (event["id"], event["revision"], r["msg_pk"], g["id"], plan["topic"], due, now),
        ).rowcount:
            continue
        yield event["id"], g, due


def inspect(db, item, r, now):
    """Called at reservation and again by the pinned Mac, using only standard library."""
    if not social_buffer.can_analyze(db, r["msg_pk"], now) or grant_id(db, r) != item["grant_id"]:
        return "blocked"
    if now < r["ts"] or now - r["ts"] > 15 * MINUTE:
        return "expired"
    proof = db.execute(
        """SELECT a.deadline_ms FROM social_leader_actions a
      JOIN social_events e ON e.id=a.event_id JOIN social_audits v ON v.msg_pk=a.source_pk AND v.mode='live'
      JOIN social_role_inputs p ON p.msg_pk=a.source_pk AND p.role='leader' AND p.grant_id=a.grant_id
      WHERE a.event_id=? AND a.grant_id=? AND a.source_pk=? AND e.person_id=? AND e.account_id=?
      AND e.chat_id=? AND e.bound_ms=? AND e.phase IN ('requested','proposed','accepted')
      AND (e.revision=a.revision OR (e.phase='accepted' AND e.due_ms IS a.deadline_ms))
      AND (a.deadline_ms IS NULL OR a.deadline_ms=coalesce(e.due_ms,e.proposed_ms))
      AND json_extract(v.data,'$.fact_engine')='model' AND json_extract(v.data,'$.engine')='model'
      AND json_extract(v.data,'$.proposal.intent') IN ('reply','followup')
      AND NOT EXISTS(SELECT 1 FROM social_event_sources s JOIN social_inputs i USING(msg_pk)
                    WHERE s.event_id=a.event_id AND i.valid=0)""",
        (
            item["event_id"],
            item["grant_id"],
            r["msg_pk"],
            r["person_id"],
            r["account_id"],
            r["chat_id"],
            r["bound_ms"],
        ),
    ).fetchone()
    if not proof or (proof[0] is not None and item["due_ms"] != proof[0]):
        return "review"
    if proof[0] is not None and proof[0] <= now + 10000:
        return "expired"
    if db.execute(
        """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=? AND
        (dirty=1 OR (valid=1 AND state IN ('buffered','queued','running'))) LIMIT 1""",
        (r["account_id"], r["chat_id"]),
    ).fetchone():
        return "wait"
    return "ready"


def details(db, event_id):
    return db.execute(
        "SELECT topic,deadline_ms FROM social_leader_actions WHERE event_id=?", (event_id,)
    ).fetchone()


def title(db, event_id, alias):
    topic, deadline = details(db, event_id)
    return f"{'落实' if deadline else '核对时间'} · {alias} · {topic}"
