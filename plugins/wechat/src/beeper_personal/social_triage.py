"""Durable, ordered social decisions for verified single-chat arrivals only.

Consume the verified contextual proposal. Decisions never grant permission.
Existing route subscriptions, frozen intake mode and notice checks still apply.
"""

import json
import re
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .followup_rules import ZONE, intake_mode, triage_excluded
from .followup_store import EVENTS, connect, milliseconds
from .followups import process_message
from .migration import ensure_received_mode
from .wechat_listener import transaction

ROUTES = {
    ("reply_needed", "reply.open", "open_reply"),
    ("material_request", "reply.open", "open_reply"),
    ("material_request", "task.suggest_material", "suggest_task"),
    ("plan_confirm", "reply.open", "open_reply"),
    ("plan_confirm", "task.plan", "open_plan"),
    ("check_in", "reply.open", "open_reply"),
    ("check_in", "task.suggest_arrival", "suggest_task"),
    ("errand_request", "reply.open", "open_reply"),
    ("errand_request", "task.suggest_errand", "suggest_task"),
}
REASONS = {
    "notice": "有件事值得看一下",
    "urgent": "紧急来信",
    "deadline": "临近截止时间",
    "decision": "需要你尽快决定",
    "risk": "有风险需核实",
}
SCRIPTS = Path.home() / ".hermes/profiles/social/scripts"
FIELDS = ("event", "action", "hook")
DDL = """CREATE TABLE IF NOT EXISTS social_triage(
 msg_pk INTEGER PRIMARY KEY REFERENCES messages, person_id TEXT NOT NULL REFERENCES people,
 queued_ms INTEGER NOT NULL, received_mode TEXT NOT NULL DEFAULT 'notify_only', state TEXT NOT NULL DEFAULT 'queued',
 attempts INTEGER NOT NULL DEFAULT 0, next_ms INTEGER NOT NULL DEFAULT 0, finished_ms INTEGER,
 reason TEXT NOT NULL DEFAULT 'none', notice TEXT NOT NULL DEFAULT 'none', notice_ms INTEGER,
 notice_attempts INTEGER NOT NULL DEFAULT 0, mirrored INTEGER NOT NULL DEFAULT 0)"""


def enable(db, now):
    """An explicit local opt-in. Never enqueue archived history on install/restart."""
    from . import social_digest
    from .social_lifecycle import enable as enable_context

    with transaction(db):
        db.execute(DDL)
        enable_context(db, now)
        social_digest.ensure(db)
        ensure_received_mode(db)
        db.execute("CREATE INDEX IF NOT EXISTS social_ready ON social_triage(state,next_ms)")
        db.execute("CREATE INDEX IF NOT EXISTS social_notice ON social_triage(notice,notice_ms)")
        db.execute("CREATE INDEX IF NOT EXISTS social_recent ON social_triage(queued_ms,msg_pk)")
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('social_since',?)", (str(now),))


def since(db):
    row = db.execute("SELECT value FROM meta WHERE key='social_since'").fetchone()
    return int(row[0]) if row else None


def _person(db, m):
    if (
        m["is_sender"] != 0
        or m["deleted"]
        or m["edited_at"]
        or not m["sender_id"]
        or m["kind"] in (None, "NOTICE", "REACTION")
    ):
        return None
    row = db.execute(
        """SELECT i.person_id FROM identities i JOIN accounts a USING(account_id)
        JOIN chats c USING(account_id) WHERE i.account_id=? AND c.id=? AND i.sender_id=?
        AND i.enabled_since_ms<=? AND a.network='WeChat' AND c.kind='single' AND c.active=1""",
        (m["account_id"], m["chat_id"], m["sender_id"], m["ts"]),
    ).fetchone()
    return row[0] if row and not triage_excluded(db, row[0]) else None


def defer(db, m, now):
    """Called inside inbox transaction immediately after full Beeper record lookup."""
    start = since(db)
    if start is None or m["ts"] < start:
        return False
    person = _person(db, m)
    if not person:
        return False
    pk = m["msg_pk"]
    if db.execute("SELECT 1 FROM episode_messages WHERE msg_pk=?", (pk,)).fetchone():
        return False
    w = db.execute(
        "SELECT * FROM message_work WHERE msg_pk=? AND change_key='initial'", (pk,)
    ).fetchone()
    if not w or w["state"] != "ready" or w["enqueued_ms"] < start // 1000 * 1000:
        return False
    if w["received_mode"] == "excluded":
        return False
    mode = intake_mode(db, person) if w["received_mode"] == "planning" else "notify_only"
    db.execute(
        "INSERT OR IGNORE INTO social_triage(msg_pk,person_id,queued_ms,received_mode) VALUES(?,?,?,?)",
        (pk, person, now, mode),
    )
    db.execute(
        "UPDATE message_work SET state='claimed',lease_until_ms=NULL WHERE msg_pk=? AND change_key='initial'",
        (pk,),
    )
    return True


def _routes(db, uid):
    from . import social_buffer

    if social_buffer.role_enabled(db):
        return set()
    if intake_mode(db, uid) != "planning":
        return set()
    return ROUTES.intersection(
        map(
            tuple,
            db.execute(
                """SELECT event_id,action_id,handler
        FROM resolved_subscriptions JOIN event_actions USING(event_id) JOIN actions USING(action_id)
        WHERE person_id=?""",
                (uid,),
            ),
        )
    )


def _data(db, job):
    start = since(db)
    if start is None or job["received_mode"] == "excluded":
        return None
    pk, uid = job["msg_pk"], job["person_id"]
    m = db.execute("SELECT * FROM messages WHERE msg_pk=?", (pk,)).fetchone()
    if not m or m["ts"] < start or _person(db, m) != uid:
        return None
    tags = db.execute(
        """SELECT t.name,t.muted FROM tags t JOIN person_tags pt USING(tag_id)
        WHERE person_id=? ORDER BY t.name""",
        (uid,),
    ).fetchall()
    user = db.execute("SELECT alias,muted FROM people WHERE person_id=?", (uid,)).fetchone()
    pending = db.execute(
        """SELECT 1 FROM followups WHERE account_id=? AND chat_id=? AND
        person_id=? AND kind='reply' AND state='pending'""",
        (m["account_id"], m["chat_id"], uid),
    ).fetchone()
    mode = intake_mode(db, uid) if job["received_mode"] == "planning" else "notify_only"
    from . import social_buffer

    if social_buffer.role_enabled(db):
        mode = "notify_only"
    routes = _routes(db, uid) if mode == "planning" else set()
    if m["kind"] != "TEXT" or not (m["text"] or "").strip() or len(m["text"]) > 4000:
        routes.discard(("plan_confirm", "task.plan", "open_plan"))
    model_input = {
        "intake_mode": mode,
        "text": (m["text"] or "")[:4000],
        "kind": m["kind"],
        "received_at": datetime.fromtimestamp(m["ts"] / 1000, ZONE).isoformat(timespec="seconds"),
        "tags": [r[0] for r in tags],
        "options": [dict(zip(FIELDS, r)) for r in sorted(routes)],
        "pending_reply": bool(pending),
    }
    return (dict(m), user[0], bool(user[1] or any(t[1] for t in tags)), routes, model_input)


def validate(value, options):
    if (
        not isinstance(value, dict)
        or set(value) != {"routes", "report"}
        or not isinstance(value["report"], str)
        or value["report"] not in (*REASONS, "none")
        or not isinstance(value["routes"], list)
        or len(value["routes"]) > len(options)
    ):
        raise ValueError
    routes = set()
    for selection in value["routes"]:
        if (
            not isinstance(selection, dict)
            or set(selection) != set(FIELDS)
            or not all(isinstance(v, str) for v in selection.values())
        ):
            raise ValueError
        route = tuple(selection[k] for k in FIELDS)
        if route not in options or route in routes:
            raise ValueError
        routes.add(route)
    if len(routes) > 1 and any(r[2] == "open_plan" for r in routes):
        raise ValueError
    return routes, value["report"]


def _rpc(script, payload, *, report=False):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    if report:
        env["SOCIAL_REPORT_ENABLED"] = "1"
    command = ["/usr/bin/python3", "-IB", str(SCRIPTS / script)]
    if report:
        command.append("--send")
    proc = subprocess.run(
        command,
        check=False,
        input=json.dumps(payload, ensure_ascii=False).encode(),
        env=env,
        cwd=SCRIPTS,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60 if report else 95,
    )
    if len(proc.stdout) > 16384 or (proc.returncode and not report):
        raise ValueError
    result = json.loads(proc.stdout)
    if not isinstance(result, dict):
        raise TypeError
    return result


def _analyze(payload):
    return _rpc("social_analyze.py", payload)


def _send(payload):
    return _rpc("social_report.py", payload, report=True)


def _finish(db, pk, now, state, reason="none"):
    db.execute(
        """UPDATE social_triage SET state=?,finished_ms=?,reason=?,notice=?,next_ms=0
        WHERE msg_pk=?""",
        (state, now, reason, "pending" if reason != "none" else "none", pk),
    )
    db.execute(
        """UPDATE message_work SET state='done',lease_until_ms=NULL
        WHERE msg_pk=? AND change_key='initial' AND state='claimed'""",
        (pk,),
    )


def _handled(db, pk):
    return db.execute(
        "SELECT 1 FROM followup_messages WHERE msg_pk=? AND role='source'", (pk,)
    ).fetchone()


def decide_one(db, *, analyze=None, clock=milliseconds):
    from . import social_audit, social_buffer

    now = clock()
    with transaction(db):
        job = db.execute(
            """SELECT * FROM social_triage WHERE state IN ('queued','running')
            AND next_ms<=? ORDER BY queued_ms,msg_pk LIMIT 1""",
            (now,),
        ).fetchone()
        if not job:
            return False
        pk, attempt = job["msg_pk"], job["attempts"] + 1
        initial = _data(db, job)
        if (
            initial is None
            or _handled(db, pk)
            or (social_buffer.enabled(db) and not social_buffer.can_analyze(db, pk, now))
        ):
            _finish(db, pk, now, "skipped")
            return True
        if analyze is None and social_audit.enabled(db):
            decision = social_audit.approved_plan(db, job, initial[3])
            if decision is None:
                # Other DMs can proceed while the context worker finishes this turn.
                db.execute("UPDATE social_triage SET next_ms=? WHERE msg_pk=?", (now + 1500, pk))
                return True
            if decision is False:
                _finish(db, pk, now, "skipped")
                return True
            selected, reason = decision
            if initial[4]["intake_mode"] == "planning":
                process_message(db, pk, now, selected=selected)
            _finish(db, pk, now, "decided", reason)
            return True
        db.execute(
            "UPDATE social_triage SET state='running',attempts=?,next_ms=? WHERE msg_pk=?",
            (attempt, now + 120000, pk),
        )
    try:
        # No SQLite lock held during inference. No model-supplied text reaches Telegram.
        routes, reason = validate((analyze or _analyze)(initial[4]), initial[3])
    except (ValueError, TypeError, RecursionError, OverflowError, OSError, subprocess.SubprocessError):
        routes, reason = None, "none"
    with transaction(db):
        now = clock()
        if not db.execute(
            "SELECT 1 FROM social_triage WHERE msg_pk=? AND state='running' AND attempts=?",
            (pk, attempt),
        ).fetchone():
            return True
        current = _data(db, job)
        if not current or current[0] != initial[0] or _handled(db, pk):
            _finish(db, pk, now, "skipped")
            return True
        if current[4] != initial[4]:
            routes, reason = None, "none"
        if routes is None and attempt < 3:
            db.execute(
                "UPDATE social_triage SET state='queued',next_ms=? WHERE msg_pk=?",
                (now + attempt * 10000, pk),
            )
            return True
        # Failures retain local follow-up detection, never authorize reporting or external actions.
        if current[4]["intake_mode"] == "planning":
            process_message(db, pk, now, selected=routes)
        _finish(db, pk, now, "fallback" if routes is None else "decided", reason)
    return True


def _notice(db, job, now):
    from . import social_audit, social_buffer

    if social_buffer.enabled(db) and not social_buffer.can_analyze(db, job["msg_pk"], now):
        return None
    info = _data(db, job)
    if not info or info[2] or job["reason"] not in REASONS:
        return None
    msg, alias, _, options, _ = info
    pk = job["msg_pk"]
    timed = False
    if social_buffer.role_enabled(db):
        from . import social_grants

        g = social_grants.resolve(
            db, job["person_id"], msg["account_id"], msg["chat_id"], msg["ts"], now, "leader.create"
        )
        if not g or g["execution"] != "apple":
            return None
        timed = db.execute(
            """SELECT 1 FROM social_leader_actions a JOIN social_effects e ON e.event_id=a.event_id
           WHERE a.source_pk=? AND a.deadline_ms>? AND e.state IN ('waiting','apple_pending','apple_sent','created')""",
            (pk, now),
        ).fetchone()
        if (
            not timed
            and db.execute(
                "SELECT 1 FROM social_leader_actions WHERE source_pk=? AND deadline_ms IS NOT NULL",
                (pk,),
            ).fetchone()
        ):
            return None
    if now - msg["ts"] > 6 * 3600000 or now < msg["ts"]:
        return None
    # Contextual decisions skip the legacy classifier (zero attempts). Check
    # their live evidence again on every delivery attempt, also for jobs that
    # migrated mid-classification. A replay can never authorize delivery.
    if job["attempts"] == 0 or (
        social_audit.enabled(db)
        and db.execute("SELECT 1 FROM social_audits WHERE mode='live' AND msg_pk=?", (pk,)).fetchone()
    ):
        decision = social_audit.approved_plan(db, job, options)
        if not decision or decision[1] != job["reason"]:
            return None
    if db.execute(
        """SELECT 1 FROM messages WHERE account_id=? AND chat_id=? AND is_sender=1
        AND deleted=0 AND ts>=? LIMIT 1""",
        (msg["account_id"], msg["chat_id"], msg["ts"]),
    ).fetchone():
        return None
    if (
        not timed
        and db.execute(
            """SELECT 1 FROM social_triage WHERE person_id=? AND reason=?
        AND notice IN ('sending','sent','unknown','duplicate') AND notice_ms>?""",
            (job["person_id"], job["reason"], now - 900000),
        ).fetchone()
    ):
        return None
    actual = _actual(db, pk)
    if not actual.issubset(options):
        return None
    items = db.execute(
        """SELECT f.followup_id,f.state,f.snooze_until_ms FROM followups f
        JOIN followup_messages fm USING(followup_id) WHERE fm.msg_pk=? AND fm.role='source'""",
        (pk,),
    ).fetchall()
    ids = [str(r[0]) for r in items if r[1] == "pending" and (not r[2] or r[2] <= now)]
    if items and not ids:
        return None
    subject = "、".join(sorted({EVENTS[r[0]] for r in actual})) or "请核对这条微信"
    if timed:
        subject = "领导有明确安排，请及时核对"
    title = "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9 ·]", alias))[:24].strip() or "已绑定联系人"
    # Only an owner-set alias, fixed vocabulary, local IDs and time. Never relay incoming text.
    when = datetime.fromtimestamp(msg["ts"] / 1000, ZONE).strftime("%m月%d日 %H:%M")
    detail = " · 跟进 #" + "、#".join(ids) if ids else ""
    return {
        "report_id": f"wechat:{pk}",
        "text": f"微信 · {REASONS[job['reason']]}\n{title} · {when}\n{subject}{detail}\n共治记录 #{pk}，请查看最新来信。",
    }


def deliver_one(db, *, send=_send, clock=milliseconds):
    now = clock()
    with transaction(db):
        # A process exit after Telegram accepted a message leaves an uncertain result.
        db.execute(
            "UPDATE social_triage SET notice='unknown' WHERE notice='sending' AND notice_ms<?",
            (now - 120000,),
        )
        job = db.execute(
            "SELECT * FROM social_triage WHERE notice='pending' AND next_ms<=? ORDER BY queued_ms,msg_pk LIMIT 1",
            (now,),
        ).fetchone()
        if not job:
            return False
        payload = _notice(db, job, now)
        pk = job["msg_pk"]
        db.execute(
            "UPDATE social_triage SET notice=?,notice_ms=?,notice_attempts=notice_attempts+1 WHERE msg_pk=?",
            ("sending" if payload else "suppressed", now, pk),
        )
    if payload is None:
        return True
    status, mirrored = "unknown", False
    try:
        res = send(payload)
        if (
            isinstance(res, dict)
            and res.get("ok") is True
            and res.get("status") in ("sent", "duplicate")
        ):
            status, mirrored = res["status"], res.get("mirrored") is True
        elif isinstance(res, dict) and res.get("status") in ("disabled", "unavailable", "invalid"):
            status = "unavailable"
    except (ValueError, TypeError, OverflowError, RecursionError, OSError, subprocess.SubprocessError):
        pass
    with transaction(db):
        # Only unavailability proven before posting can be retried. Re-check tags, replies
        # and the destination on each attempt. A lost receipt never enters this path.
        retry_at = 0
        if status == "unavailable" and res.get("status") == "unavailable" and job["notice_attempts"] < 2:
            status = "pending"
            retry_at = clock() + (30000, 120000)[job["notice_attempts"]]
        db.execute(
            "UPDATE social_triage SET notice=?,mirrored=?,next_ms=? WHERE msg_pk=? AND notice='sending'",
            (status, mirrored, retry_at, pk),
        )
    return True


def _actual(db, pk):
    return set(
        map(
            tuple,
            db.execute(
                """SELECT event_id,action_id,handler FROM action_sources
        JOIN actions USING(action_id) WHERE scope_key=?""",
                (f"msg:{pk}",),
            ),
        )
    )


def overview(db, *, limit=20, pk=None):
    start = since(db)
    if start is None:
        return {"enabled": False, "records": []}
    info = {"enabled": True, "since": start, "records": []}
    info["states"] = dict(db.execute("SELECT state,count(*) FROM social_triage GROUP BY state"))
    info["notices"] = dict(db.execute("SELECT notice,count(*) FROM social_triage GROUP BY notice"))
    where, args = ("", ()) if pk is None else ("WHERE t.msg_pk=?", (pk,))
    rows = db.execute(
        f"""SELECT t.*,m.ts,p.alias,m.deleted,m.edited_at FROM social_triage t
        JOIN messages m USING(msg_pk) JOIN people p ON t.person_id=p.person_id {where}
        ORDER BY t.queued_ms DESC,t.msg_pk DESC LIMIT ?""",
        (*args, limit),
    )
    for row in rows:
        item = {
            k: row[k]
            for k in (
                "msg_pk",
                "ts",
                "alias",
                "received_mode",
                "state",
                "reason",
                "notice",
                "mirrored",
                "person_id",
            )
        }
        item["routes"] = [dict(zip(FIELDS, r)) for r in sorted(_actual(db, row["msg_pk"]))]
        item["withdrawn"] = bool(row["deleted"] or row["edited_at"])
        item["items"] = [
            r[0]
            for r in db.execute(
                "SELECT followup_id FROM followup_messages WHERE msg_pk=? AND role='source'",
                (row["msg_pk"],),
            )
        ]
        info["records"].append(item)
    return info


def serve(data, config):
    with connect(data / "archive.sqlite3", write=True) as db:
        if since(db) is None:
            raise RuntimeError("Enable social triage explicitly before starting")
        while True:
            if "WeChat" not in (config / "networks").read_text().splitlines():
                return
            try:
                if not deliver_one(db) and not decide_one(db):
                    time.sleep(2)
            except sqlite3.OperationalError:
                time.sleep(5)
