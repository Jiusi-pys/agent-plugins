"""Dispatch owner-scoped Apple rules only to the pinned, live EventKit poll.

The ordinary inbox worker reserves one stable business key per effect. The
paired bridge acquires the archive write fence first, revalidates everything,
then journals the handoff *before* releasing a command to the Mac. A lost
response is reconciled by request id, never by retrying an uncertain save.
Keep this module standard-library only for the isolated bridge interpreter.
"""

import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import apple_actions as apple
from . import social_buffer, social_leader, social_poll
from . import social_grants as grants
from .followup_rules import MINUTE, ZONE


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS social_apple_jobs(
        effect_id INTEGER PRIMARY KEY REFERENCES social_effects,
        request_id TEXT NOT NULL UNIQUE, receipt TEXT, receipt_ms INTEGER)""")


def reserve(db, effect, binding):
    # Stable across process restarts and an archive restore. Neither the
    # external request id nor the title contains a message body.
    msg = db.execute(
        "SELECT account_id,chat_id,id FROM messages WHERE msg_pk=?", (effect["source_pk"],)
    ).fetchone()
    key = json.dumps(["social-v1", binding, *msg, effect["capability"]], separators=(",", ":"))
    if effect["capability"] == social_leader.CAP:
        kind = db.execute("SELECT kind FROM social_events WHERE id=?", (effect["event_id"],)).fetchone()[
            0
        ]
        key += ":" + kind
    rid = hashlib.sha256(key.encode()).hexdigest()[:32]
    if not db.execute(
        """INSERT INTO social_apple_jobs(effect_id,request_id)
        VALUES(?,?) ON CONFLICT DO NOTHING""",
        (effect["id"], rid),
    ).rowcount:
        return "review"
    return "apple_pending"


def _state(db, eid, state, now):
    db.execute("UPDATE social_effects SET state=?,updated_ms=? WHERE id=?", (state, now, eid))
    if state in ("expired", "blocked", "quota", "failed", "withdrawn"):
        db.execute(
            """UPDATE social_windows SET state=?,updated_ms=? WHERE state='notified'
          AND id=(SELECT window_id FROM social_effects WHERE id=? AND capability='reply.create')""",
            (state, now, eid),
        )


def _source(db, job, now):
    cap = job["capability"]
    r = db.execute(
        "SELECT * FROM social_inputs WHERE msg_pk=? AND valid=1", (job["source_pk"],)
    ).fetchone()
    if not r or r["person_id"] != job["person_id"] or cap not in grants.ALL_CAPABILITIES:
        return None, None
    gid = (
        social_leader.grant_id(db, r)
        if cap == social_leader.CAP
        else r["game_id"]
        if cap == "game.create"
        else r["watch_id"]
    )
    if gid != job["grant_id"] or (r["direction"] == "peer") != (
        cap in ("reply.create", social_leader.CAP)
    ):
        return None, None
    g = grants.resolve(db, r["person_id"], r["account_id"], r["chat_id"], r["ts"], now, cap)
    if not g or g["execution"] != "apple" or g["id"] != gid or g["bound_ms"] != r["bound_ms"]:
        return None, None
    return r, g


def alarm(db, now):
    margin = apple.DELIVERY_MS + 1000 if social_buffer.enabled(db) else MINUTE
    return (now + margin) // 1000 * 1000


def _check(db, job, now, *, claiming=True):
    """No stale timers, inferred recipients, arbitrary titles or unrelated checkmarks."""
    cap = job["capability"]
    r, g = _source(db, job, now)
    if not g:
        if (
            cap == "reply.create"
            and db.execute(
                "SELECT 1 FROM social_inputs WHERE msg_pk=? AND valid=0", (job["source_pk"],)
            ).fetchone()
        ):
            return "withdrawn"
        return "blocked"
    sliding = social_buffer.enabled(db)
    if now < job["created_ms"] or (
        (not sliding or cap == "game.create") and now > job["created_ms"] + 15 * MINUTE
    ):
        return "expired"
    if db.execute(
        """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=?
        AND dirty=1 AND ts<=? LIMIT 1""",
        (r["account_id"], r["chat_id"], now),
    ).fetchone():
        return "wait"
    barrier = r["ts"]
    if cap == social_leader.CAP:
        decision = social_leader.inspect(db, job, r, now)
        if decision != "ready":
            return decision
        due = social_leader.details(db, job["event_id"])[1] or alarm(db, now)
        if grants.quiet(g, due, cap):
            return "expired"
    elif cap == "game.create":
        if sliding and not social_buffer.can_analyze(db, r["msg_pk"]):
            return "blocked"
        event = db.execute(
            """SELECT * FROM social_events WHERE id=? AND person_id=? AND account_id=?
            AND chat_id=? AND bound_ms=? AND kind='game' AND phase='accepted' AND due_ms=?""",
            (
                job["event_id"],
                r["person_id"],
                r["account_id"],
                r["chat_id"],
                r["bound_ms"],
                job["due_ms"],
            ),
        ).fetchone()
        if (
            not event
            or not db.execute(
                """SELECT 1 FROM social_inputs WHERE msg_pk=? AND valid=1
            AND game_id=? AND direction='peer'""",
                (event["origin"], g["id"]),
            ).fetchone()
        ):
            return "review"
        if not job["due_ms"] or job["due_ms"] <= now or grants.quiet(g, job["due_ms"], cap):
            return "expired"
        if db.execute(
            """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=? AND valid=1
            AND state IN ('buffered','queued','running')""",
            (r["account_id"], r["chat_id"]),
        ).fetchone():
            return "wait"
        if not db.execute(
            """SELECT 1 FROM social_audits WHERE mode='live' AND msg_pk=?
             AND json_extract(data,'$.fact_engine')='model' AND json_extract(data,'$.engine')='model'
             AND json_extract(data,'$.proposal.intent')='activity'
             AND EXISTS(SELECT 1 FROM social_audits origin WHERE origin.mode='live' AND origin.msg_pk=?
                        AND json_extract(origin.data,'$.fact_engine')='model')""",
            (r["msg_pk"], event["origin"]),
        ).fetchone():
            return "review"
    else:
        w = db.execute(
            """SELECT * FROM social_windows WHERE id=? AND grant_id=? AND person_id=?
            AND account_id=? AND chat_id=? AND bound_ms=?""",
            (job["window_id"], g["id"], r["person_id"], r["account_id"], r["chat_id"], r["bound_ms"]),
        ).fetchone()
        if not w:
            return "blocked"
        if cap == "reply.create":
            if (
                w["state"] != "notified"
                or w["first_pk"] != r["msg_pk"]
                or w["reply_pk"]
                or db.execute(
                    """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=? AND person_id=?
                AND bound_ms=? AND valid=1 AND ts>=? AND direction='owner'""",
                    (r["account_id"], r["chat_id"], r["person_id"], r["bound_ms"], r["ts"]),
                ).fetchone()
            ):
                return "blocked"
            barrier = w["due_ms"]
            if social_buffer.enabled(db):
                if social_buffer.has_unfinished(db, r["person_id"], w["id"]):
                    return "blocked"
                barrier = max(barrier, social_buffer.gated_due(db, r, now))
                if now < barrier:
                    return "wait"
            if now > barrier + 15 * MINUTE or grants.quiet(g, alarm(db, now), cap):
                return "expired"
        elif w["state"] != "answered" or w["reply_pk"] != r["msg_pk"] or not _original(db, job):
            return "review"
    if not social_poll.fresh(db, r["account_id"], r["chat_id"], barrier, now):
        if claiming:
            social_poll.request(db, r["account_id"], r["chat_id"], now)
        return "wait"
    day = datetime.fromtimestamp(now / 1000, ZONE).date().isoformat()
    if job["charged_day"] is not None:
        return "review"
    if (
        db.execute(
            """SELECT count(*) FROM social_effects e JOIN social_apple_jobs j ON e.id=j.effect_id
            WHERE e.person_id=? AND e.charged_day=?""",
            (g["person_id"], day),
        ).fetchone()[0]
        >= g["daily_cap"]
    ):
        return "wait" if sliding and cap == "reply.complete" else "quota"
    return "ready"


def _original(db, job):
    return db.execute(
        """SELECT j.request_id FROM social_apple_jobs j JOIN social_effects e ON e.id=j.effect_id
        WHERE e.id=? AND e.window_id=? AND e.grant_id=? AND e.state='created' AND e.capability='reply.create'
        AND j.receipt='created'""",
        (job["original_id"], job["window_id"], job["grant_id"]),
    ).fetchone()


def title(alias, cap):
    return "和" + alias + "玩游戏" if cap == "game.create" else "回复" + alias


_JOBS = """SELECT e.*,j.request_id,j.receipt,j.receipt_ms FROM social_apple_jobs j
     JOIN social_effects e ON j.effect_id=e.id """


def _record(db, job, receipt, now, due):
    if job["receipt"] == receipt:
        return
    db.execute(
        "UPDATE social_apple_jobs SET receipt=?,receipt_ms=? WHERE effect_id=?",
        (receipt, now, job["id"]),
    )
    day = datetime.fromtimestamp(now / 1000, ZONE).date().isoformat()
    db.execute(
        "UPDATE social_effects SET charged_day=coalesce(charged_day,?) WHERE id=?", (day, job["id"])
    )
    if job["capability"] in ("reply.create", social_leader.CAP):
        db.execute("UPDATE social_effects SET due_ms=?,alarm_ms=? WHERE id=?", (due, due, job["id"]))
    if job["state"] != "review":
        _state(db, job["id"], "apple_sent" if receipt == "dispatched" else receipt, now)


def sync(db, now):
    """Recover handoffs even if the bridge died between the two database commits."""
    jobs = db.execute(
        _JOBS
        + """WHERE e.state IN ('apple_pending','apple_sent')
        OR (e.state IN ('review','unknown') AND j.receipt IN ('dispatched','unknown'))""",
    ).fetchall()
    if not jobs:
        return
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return
    data = Path(path).parent
    for job in jobs:
        status = apple.reminder_status(data, job["request_id"])
        state = status["status"]
        if state == "not_found":
            if job["state"] != "apple_pending":
                _state(db, job["id"], "unknown", now)
                continue
            decision = _check(db, job, now, claiming=False)
            if decision not in ("ready", "wait"):
                _state(db, job["id"], decision, now)
        elif state in ("dispatched", *apple.RESULTS) and "due_ms" in status:
            _record(db, job, state, now, status["due_ms"])
        elif now - job["created_ms"] > 15 * MINUTE:
            _state(db, job["id"], "unknown", now)


def _handoff(data, db, actions, job, poll, now):
    live = apple._active(actions, now)
    if (
        not live
        or live["poll"] != poll
        or actions.execute(
            "SELECT 1 FROM requests WHERE poll=? AND status='pending'", (poll,)
        ).fetchone()
    ):
        return None
    status = apple._status(data, actions, now)
    if not status["ready"]:
        return None
    rid = job["request_id"]
    binding = grants.apple_binding(db, job["grant_id"])
    if not binding or binding != status["binding"]:
        _state(db, job["id"], "blocked", now)
        return None
    if apple._lookup(actions, rid):
        # A prior handoff is authoritative. Only the receipt worker may adopt it.
        return None
    cap = job["capability"]
    if cap == "reply.complete":
        op = "complete"
        origin = _original(db, job)[0]
        prev = apple._created(actions, origin)
        if not prev or prev["binding"] != binding or apple._blocked(actions, origin, now):
            _state(db, job["id"], "review", now)
            return None
        label, due = "", prev["due_ms"]
    else:
        op = "create"
        origin = rid
        alias = db.execute("SELECT alias FROM people WHERE person_id=?", (job["person_id"],)).fetchone()[
            0
        ]
        label = (
            social_leader.title(db, job["event_id"], alias)
            if cap == social_leader.CAP
            else title(alias, cap)
        )
        if not alias.strip() or not label.isprintable() or len(label) > 200:
            _state(db, job["id"], "review", now)
            return None
        # Allow for Mac delivery and an absolute EventKit alarm after the 5 minute gate.
        if cap == social_leader.CAP:
            due = social_leader.details(db, job["event_id"])[1] or alarm(db, now)
        else:
            due = alarm(db, now) if cap == "reply.create" else job["due_ms"]
    expiry = now + apple.DELIVERY_MS
    if op == "create":
        expiry = min(due, expiry)
    delivery = secrets.token_hex(16)
    apple._expire(actions, poll, now)
    actions.execute(
        """INSERT INTO requests(request_id,fingerprint,poll,title,due_ms,expires_ms,
        updated_ms,status,delivery,op,binding,origin_id) VALUES(?,?,?,NULL,?,?,?,'dispatched',?,?,?,?)""",
        (
            rid,
            apple._digest(op, binding, origin, due, label),
            poll,
            due,
            expiry,
            now,
            delivery,
            op,
            binding,
            origin,
        ),
    )
    return {
        "op": op,
        "binding": binding,
        "origin_id": origin,
        "request_id": rid,
        "delivery": delivery,
        "title": label,
        "due_ms": due,
        "expires_ms": expiry,
    }


def claim(data, poll):
    """Called from one authenticated Mac poll, after giving manual requests priority."""
    path = data / "archive.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.4)) as db:
        db.row_factory = sqlite3.Row
        if (
            not db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_apple_jobs'").fetchone()
            or not db.execute(
                "SELECT 1 FROM social_effects WHERE state='apple_pending' LIMIT 1"
            ).fetchone()
        ):
            return None
        with db:
            db.execute("BEGIN IMMEDIATE")
            stamp = db.execute("SELECT value FROM meta WHERE key='social_context_heartbeat'").fetchone()
            if not stamp or not 0 <= apple._now() - int(stamp[0]) < 30000:
                return None
            jobs = db.execute(
                _JOBS
                + """WHERE e.state='apple_pending' AND j.receipt IS NULL
                ORDER BY (e.capability='reply.complete') DESC,e.id LIMIT 32"""
            ).fetchall()
            for job in jobs:
                with apple._db(data, write=True) as actions:
                    now = apple._now()
                    if apple._lookup(actions, job["request_id"]):
                        continue
                    decision = _check(db, job, now)
                    if decision != "ready":
                        if decision != "wait":
                            _state(db, job["id"], decision, now)
                        continue
                    result = _handoff(data, db, actions, job, poll, now)
                if result:
                    _record(db, job, "dispatched", now, result["due_ms"])
                    return result
    return None
