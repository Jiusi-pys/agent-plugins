"""Durable conversation evidence, independent of the authority to act.

This worker creates simulations or reserves explicitly authorized Apple work.
Only a pinned, authenticated Mac poll can claim a real reminder. Network inference runs outside the write lock.
"""

import logging
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import (
    social_apple,
    social_audit,
    social_buffer,
    social_context,
    social_grants,
    social_leader,
    social_plan,
    social_poll,
    social_scheduler,
)
from .followup_rules import MINUTE, ZONE, compact, triage_excluded
from .followup_store import connect, milliseconds
from .wechat_listener import transaction

LOG = logging.getLogger(__name__)
DDL = """
CREATE TABLE IF NOT EXISTS social_inputs(
 msg_pk INTEGER PRIMARY KEY REFERENCES messages,person_id TEXT NOT NULL REFERENCES people,
 account_id TEXT NOT NULL,chat_id TEXT NOT NULL,bound_ms INTEGER NOT NULL,
 ts INTEGER NOT NULL,direction TEXT NOT NULL,valid INTEGER NOT NULL,
 state TEXT NOT NULL,dirty INTEGER NOT NULL DEFAULT 1,lease INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0,engine TEXT,watch_id INTEGER,game_id INTEGER);
CREATE INDEX IF NOT EXISTS social_input_scope ON social_inputs(account_id,chat_id,person_id,bound_ms,ts);
CREATE INDEX IF NOT EXISTS social_input_queue ON social_inputs(state,ts,msg_pk);
CREATE INDEX IF NOT EXISTS social_input_changes ON social_inputs(dirty);
CREATE TABLE IF NOT EXISTS social_windows(
 id INTEGER PRIMARY KEY, person_id TEXT NOT NULL,account_id TEXT NOT NULL,chat_id TEXT NOT NULL,
 bound_ms INTEGER NOT NULL,grant_id INTEGER NOT NULL REFERENCES social_grants,
 first_pk INTEGER NOT NULL REFERENCES social_inputs,reply_pk INTEGER REFERENCES social_inputs,
 start_ms INTEGER NOT NULL,due_ms INTEGER NOT NULL,state TEXT NOT NULL,updated_ms INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS social_one_open ON social_windows(account_id,chat_id)
 WHERE state IN ('open','notified');
CREATE TABLE IF NOT EXISTS social_events(
 id INTEGER PRIMARY KEY,person_id TEXT NOT NULL,account_id TEXT NOT NULL,chat_id TEXT NOT NULL,
 bound_ms INTEGER NOT NULL,kind TEXT NOT NULL,phase TEXT NOT NULL,origin INTEGER NOT NULL REFERENCES social_inputs,
 proposer TEXT,due_ms INTEGER,proposed_ms INTEGER,last_ts INTEGER NOT NULL,revision INTEGER NOT NULL,
 updated_ms INTEGER NOT NULL, UNIQUE(origin,kind));
CREATE INDEX IF NOT EXISTS social_event_scope ON social_events(person_id,account_id,chat_id,phase);
CREATE TABLE IF NOT EXISTS social_revisions(
 event_id INTEGER NOT NULL REFERENCES social_events,revision INTEGER NOT NULL,
 msg_pk INTEGER NOT NULL REFERENCES social_inputs,phase TEXT NOT NULL,due_ms INTEGER,proposed_ms INTEGER,
 updated_ms INTEGER NOT NULL,PRIMARY KEY(event_id,revision),UNIQUE(event_id,msg_pk,phase));
CREATE TABLE IF NOT EXISTS social_event_sources(
 msg_pk INTEGER NOT NULL REFERENCES social_inputs,event_id INTEGER NOT NULL REFERENCES social_events,
 PRIMARY KEY(msg_pk,event_id));
CREATE TABLE IF NOT EXISTS social_effects(
 id INTEGER PRIMARY KEY, person_id TEXT NOT NULL,capability TEXT NOT NULL,grant_id INTEGER NOT NULL,
 window_id INTEGER REFERENCES social_windows,event_id INTEGER REFERENCES social_events,
 original_id INTEGER REFERENCES social_effects,source_pk INTEGER NOT NULL REFERENCES social_inputs,
 due_ms INTEGER,alarm_ms INTEGER,state TEXT NOT NULL,created_ms INTEGER NOT NULL,
 updated_ms INTEGER NOT NULL,charged_day TEXT,
 CHECK ((window_id IS NULL)<>(event_id IS NULL)),
 UNIQUE(window_id,capability),UNIQUE(event_id,capability));
CREATE INDEX IF NOT EXISTS social_effect_wait ON social_effects(state);
CREATE INDEX IF NOT EXISTS social_effect_quota ON social_effects(grant_id,charged_day)
"""
SCOPE = "person_id=? AND account_id=? AND chat_id=? AND bound_ms=?"
ACTIVE = "phase NOT IN ('declined','cancelled','completed','review','expired')"


def enable(db, now):
    social_grants.ensure(db)
    social_poll.ensure(db)
    for sql in DDL.split(";"):
        db.execute(sql)
    social_audit.ensure(db, now)
    social_apple.ensure(db)
    # Replace the pre-upgrade trigger in the enable transaction. A type-only
    # repair (for example TEXT -> NOTICE) also withdraws the original evidence.
    db.execute("DROP TRIGGER IF EXISTS social_remove_evidence")
    db.execute("""CREATE TRIGGER social_remove_evidence AFTER UPDATE ON messages
      WHEN NEW.deleted<>0 OR NEW.edited_at IS NOT OLD.edited_at OR NEW.text IS NOT OLD.text
        OR NEW.kind IS NOT OLD.kind
        OR NEW.is_sender IS NOT OLD.is_sender OR NEW.sender_id IS NOT OLD.sender_id OR NEW.ts<>OLD.ts
      BEGIN UPDATE social_inputs SET valid=0,dirty=1,state='withdrawn'
        WHERE msg_pk=NEW.msg_pk AND valid=1; END""")
    db.execute("INSERT OR IGNORE INTO meta VALUES('social_context_since',?)", (str(now),))


def _scope(r):
    return tuple(r[k] for k in ("person_id", "account_id", "chat_id", "bound_ms"))


def _peer(db, account, chat):
    peers = db.execute(
        """SELECT DISTINCT m.sender_id,i.person_id,i.enabled_since_ms
        FROM messages m JOIN accounts a USING(account_id)
        JOIN chats c ON c.account_id=m.account_id AND c.id=m.chat_id
        LEFT JOIN identities i USING(account_id,sender_id)
        WHERE m.account_id=? AND m.chat_id=? AND a.network='WeChat' AND c.kind='single'
        AND c.active=1 AND m.is_sender=0 AND m.deleted=0 AND m.kind NOT IN ('NOTICE','REACTION')
        LIMIT 2""",
        (account, chat),
    ).fetchall()
    return peers[0] if len(peers) == 1 and peers[0][0] and peers[0][1] else None


def _manual(db, m):
    if compact(m["text"]).startswith(
        ("自动回复", "[自动回复]", "【自动回复】", "系统消息", "发送失败", "[发送失败]")
    ):
        return False
    file = db.execute("PRAGMA database_list").fetchone()[2]
    if not file:
        return True
    path = Path(file).with_name("outbox.sqlite3")
    if not path.exists():
        return Path(file).parent != Path.home() / ".local/state/beeper-personal"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.3)) as q:
            return not q.execute(
                """SELECT 1 FROM jobs WHERE account_id=? AND chat_id=?
                AND (message_id=? OR pending_id=? OR (message_id IS NULL AND
                state IN ('sending','pending','unknown','checking','sent') AND text=?
                AND abs(due-?)<=900)) LIMIT 1""",
                (m["account_id"], m["chat_id"], m["id"], m["id"], m["text"], m["ts"] // 1000),
            ).fetchone()
    except sqlite3.Error:
        return False


def capture(db, m, now):
    """Called inside the durable inbox UPSERT. Freeze eligibility even on exclusion."""
    start = db.execute("SELECT value FROM meta WHERE key='social_context_since'").fetchone()
    if not start or m["ts"] < int(start[0]) or m["ts"] > now + MINUTE or m["deleted"] or m["edited_at"]:
        return
    if m["is_sender"] is None or m["kind"] in (
        None,
        "NOTICE",
        "REACTION",
        "SYSTEM",
        "TYPING",
        "RECEIPT",
    ):
        return
    if db.execute("SELECT 1 FROM social_inputs WHERE msg_pk=?", (m["msg_pk"],)).fetchone():
        return
    account, chat = m["account_id"], m["chat_id"]
    peer = _peer(db, account, chat)
    if not peer or m["ts"] < peer[2] or (not m["is_sender"] and m["sender_id"] != peer[0]):
        return
    person = peer[1]
    buffered = social_buffer.enabled(db)
    policy = social_buffer.mode(db, person) if buffered else None
    if buffered:
        if policy == "archive":
            social_buffer.note(db, person, m["ts"], m["msg_pk"])
        if policy in ("filter", "archive"):
            return
        if m["ts"] < int(db.execute("SELECT value FROM meta WHERE key='social_db_since'").fetchone()[0]):
            return
    roles = social_buffer.role_enabled(db)
    if roles and m["ts"] < int(
        db.execute("SELECT value FROM meta WHERE key='role_policy_since'").fetchone()[0]
    ):
        return
    owner = bool(m["is_sender"])
    valid = not triage_excluded(db, person) and (not owner or _manual(db, m))

    def grant(cap):
        if valid:
            rule = social_grants.resolve(db, person, account, chat, m["ts"], max(now, m["ts"]), cap)
            return rule and rule["id"]

    db.execute(
        """INSERT INTO social_inputs(msg_pk,person_id,account_id,chat_id,bound_ms,ts,
        direction,valid,state,dirty,watch_id,game_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            m["msg_pk"],
            person,
            account,
            chat,
            peer[2],
            m["ts"],
            "owner" if owner else "peer",
            int(valid),
            ("buffered" if policy in ("close", "leader") else "local" if buffered else "queued")
            if valid
            else "ignored",
            int(valid),
            grant("reply.complete" if owner else "reply.create"),
            grant("game.create") if not roles and policy != "review" else None,
        ),
    )
    if valid and buffered:
        social_buffer.record(db, _input(db, m["msg_pk"]), policy, now)


def _current(db, r):
    person, account, chat, bound = _scope(r)
    peer = _peer(db, account, chat)
    return peer and tuple(peer)[1:] == (person, bound) and not triage_excluded(db, person)


def _input(db, pk):
    return db.execute("SELECT * FROM social_inputs WHERE msg_pk=?", (pk,)).fetchone()


def _grant(db, r, now, cap):
    gid = (
        social_leader.grant_id(db, r)
        if cap == social_leader.CAP
        else r["game_id" if cap == "game.create" else "watch_id"]
    )
    if not gid or not r["valid"]:
        return
    g = social_grants.resolve(db, *_scope(r)[:3], r["ts"], now, cap)
    if g and g["id"] == gid and g["bound_ms"] == r["bound_ms"]:
        return g


def _effect(db, source, cap, gid, now, *, window=None, event=None, due=None, original=None):
    db.execute(
        """INSERT INTO social_effects(person_id,capability,grant_id,window_id,event_id,
        original_id,source_pk,due_ms,alarm_ms,state,created_ms,updated_ms)
        VALUES(?,?,?,?,?,?,?,?,?,'waiting',?,?) ON CONFLICT DO NOTHING""",
        (source["person_id"], cap, gid, window, event, original, source["msg_pk"], due, due, now, now),
    )


def _invalidate(db, pk, now):
    for event in db.execute(
        """SELECT e.* FROM social_events e JOIN social_event_sources s
            ON s.event_id=e.id WHERE s.msg_pk=? AND e.phase<>'review'""",
        (pk,),
    ).fetchall():
        _revise(db, event["id"], pk, "review", event["due_ms"], None, None, event["last_ts"], now)
    db.execute(
        """UPDATE social_effects SET state='review',updated_ms=? WHERE source_pk=?
                OR window_id IN (SELECT id FROM social_windows WHERE first_pk=? OR reply_pk=?)""",
        (now, pk, pk, pk),
    )


def _windows(db, scope, now):
    # Last successful reply splits a burst. Rebuild the remaining segment in
    # timestamp order, including pages arriving newest first and withdrawals.
    w = db.execute(
        f"SELECT * FROM social_windows WHERE {SCOPE} AND state IN ('open','notified')", scope
    ).fetchone()
    last = (
        db.execute(
            f"""SELECT max(ts) FROM social_inputs WHERE {SCOPE} AND valid=1
        AND direction='owner' AND ts<=?""",
            (*scope, now),
        ).fetchone()[0]
        or 0
    )
    if w:
        reply = db.execute(
            f"""SELECT * FROM social_inputs WHERE {SCOPE} AND valid=1 AND direction='owner'
            AND ts>=? AND ts<=? ORDER BY ts,msg_pk LIMIT 1""",
            (*scope, w["start_ms"], now),
        ).fetchone()
        if reply:
            db.execute(
                "UPDATE social_windows SET state='answered',reply_pk=?,updated_ms=? WHERE id=?",
                (reply["msg_pk"], now, w["id"]),
            )
            item = db.execute(
                """SELECT * FROM social_effects WHERE window_id=? AND capability='reply.create'
                AND state IN ('simulated','created')""",
                (w["id"],),
            ).fetchone()
            if item and reply["watch_id"] == w["grant_id"] and _grant(db, reply, now, "reply.complete"):
                _effect(
                    db, reply, "reply.complete", w["grant_id"], now, window=w["id"], original=item["id"]
                )
            w = None
    # A terminated window consumes only its own burst. A later withdrawal of
    # the reply must not resurrect it. Do not mask a new grant's first inbound.
    fence = db.execute(
        """SELECT max(CASE WHEN w.reply_pk IS NOT NULL THEN reply.ts
        WHEN w.state='withdrawn' AND EXISTS(SELECT 1 FROM social_effects e
            JOIN social_apple_jobs j ON j.effect_id=e.id WHERE e.window_id=w.id
            AND j.receipt IS NULL AND e.capability='reply.create') THEN w.start_ms-1
        ELSE w.updated_ms END) FROM social_windows w
        LEFT JOIN social_inputs reply ON reply.msg_pk=w.reply_pk
        WHERE w.person_id=? AND w.account_id=? AND w.chat_id=? AND w.bound_ms=?
        AND w.grant_id IN (SELECT id FROM social_grants WHERE revoked_ms IS NULL)
        AND w.state NOT IN ('open','notified')""",
        scope,
    ).fetchone()[0]
    last = max(last, fence or 0)
    first = db.execute(
        f"""SELECT * FROM social_inputs WHERE {SCOPE} AND direction='peer' AND valid=1
        AND watch_id IN (SELECT id FROM social_grants WHERE revoked_ms IS NULL) AND ts>? AND ts<=? ORDER BY ts,msg_pk LIMIT 1""",
        (*scope, last, now),
    ).fetchone()
    g = first and _grant(db, first, now, "reply.create")
    if w and (not g or g["id"] != w["grant_id"]):
        db.execute(
            "UPDATE social_windows SET state=?,updated_ms=? WHERE id=?",
            ("blocked" if first else "withdrawn", now, w["id"]),
        )
        w = None
    if not g:
        return
    db.execute(
        """UPDATE social_windows SET state='blocked',updated_ms=?
        WHERE state IN ('open','notified') AND account_id=? AND chat_id=?
        AND (grant_id<>? OR bound_ms<>?)""",
        (now, scope[1], scope[2], g["id"], scope[3]),
    )
    sliding = social_buffer.enabled(db)
    due = (
        social_buffer.gated_due(db, first, now) if sliding else first["ts"] + g["wait_minutes"] * MINUTE
    )
    if w:
        # A claimed or completed item is the only reminder for this round.
        if sliding and w["state"] == "notified":
            if db.execute(
                """SELECT 1 FROM social_effects e WHERE e.window_id=? AND e.capability='reply.create'
                AND e.state IN ('waiting','apple_pending')""",
                (w["id"],),
            ).fetchone():
                db.execute(
                    "UPDATE social_windows SET due_ms=?,updated_ms=? WHERE id=?", (due, now, w["id"])
                )
            return
        if w["first_pk"] != first["msg_pk"] or w["due_ms"] != due:
            db.execute(
                "UPDATE social_windows SET first_pk=?,start_ms=?,due_ms=?,updated_ms=? WHERE id=?",
                (first["msg_pk"], first["ts"], due, now, w["id"]),
            )
        return
    if db.execute(
        """SELECT 1 FROM social_windows WHERE account_id=? AND chat_id=? AND
        state IN ('open','notified')""",
        (scope[1], scope[2]),
    ).fetchone():
        return
    db.execute(
        """INSERT INTO social_windows(person_id,account_id,chat_id,bound_ms,grant_id,first_pk,
        start_ms,due_ms,state,updated_ms) VALUES(?,?,?,?,?,?,?,?,'open',?)""",
        (*scope, g["id"], first["msg_pk"], first["ts"], due, now),
    )


def _revise(db, eid, pk, phase, due, proposed, proposer, ts, now):
    db.execute(
        """UPDATE social_events SET phase=?,due_ms=?,proposed_ms=?,proposer=?,
            revision=revision+1,last_ts=?,updated_ms=? WHERE id=?""",
        (phase, due, proposed, proposer, ts, now, eid),
    )
    db.execute(
        """INSERT INTO social_revisions SELECT id,revision,?,phase,due_ms,proposed_ms,updated_ms
                  FROM social_events WHERE id=?""",
        (pk, eid),
    )
    if phase != "accepted":
        db.execute(
            """UPDATE social_effects SET state='review',updated_ms=? WHERE event_id=?
            AND state IN ('waiting','simulated','created','apple_pending','apple_sent')""",
            (now, eid),
        )


def _events(db, r):
    # A renewed grant must not receive event metadata from a previous grant.
    grant = social_leader.grant_id(db, r)
    guard = (
        """AND EXISTS (SELECT 1 FROM social_role_inputs p
        WHERE p.msg_pk=social_events.origin AND p.role='leader' AND p.grant_id=?)"""
        if grant
        else ""
    )
    return db.execute(
        f"""SELECT * FROM social_events WHERE {SCOPE} AND {ACTIVE} {guard}
        AND last_ts<=? AND (last_ts>=? OR coalesce(proposed_ms,due_ms)>=?)
        ORDER BY last_ts DESC,id DESC LIMIT 12""",
        (
            *_scope(r),
            *((grant,) if grant else ()),
            r["ts"],
            r["ts"] - 45 * MINUTE,
            r["ts"] - 45 * MINUTE,
        ),
    ).fetchall()


def _apply(db, r, fact, now):
    pk, ts, actor = r["msg_pk"], r["ts"], r["direction"]
    kind, phase, at = fact["kind"], fact["phase"], fact["due_ms"]
    candidates = [e for e in _events(db, r) if e["kind"] == kind]
    match = next((e for e in candidates if e["id"] == fact["ref"]), None)
    if fact["ref"] is not None and not match:
        return
    if (
        phase in ("proposed", "requested")
        and at
        and db.execute(
            f"""SELECT 1 FROM social_events
        WHERE {SCOPE} AND kind=? AND last_ts>? AND (due_ms=? OR proposed_ms=?) LIMIT 1""",
            (*_scope(r), kind, ts, at, at),
        ).fetchone()
    ):
        return
    if phase in ("proposed", "requested", "mention"):
        if not match and phase != "mention" and social_leader.grant_id(db, r):
            # Separate assignments may have the same kind and deadline, or neither has a time.
            # Without a confirmed reference, only collapse exact repetitions.
            def body(source):
                return compact(
                    db.execute("SELECT text FROM messages WHERE msg_pk=?", (source,)).fetchone()[0] or ""
                )

            current = body(pk)
            candidates = [
                e
                for e in candidates
                if current and e["proposer"] == actor and body(e["origin"]) == current
            ]
        same = [e for e in candidates if (e["proposed_ms"] or e["due_ms"]) == at]
        if not match and len(same) == 1:
            match = same[0]
        elif match and at and (match["proposed_ms"] or match["due_ms"]) not in (None, at):
            match = None
        elif (
            not match
            and len(candidates) == 1
            and not (candidates[0]["proposed_ms"] or candidates[0]["due_ms"])
        ):
            match = candidates[0]
    if match:
        eid = match["id"]
        due, proposed, offered = match["due_ms"], match["proposed_ms"], match["proposer"]
    else:
        if phase not in ("proposed", "mention", "requested", "tentative"):
            return
        cursor = db.execute(
            """INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,kind,phase,
            origin,last_ts,revision,updated_ms) VALUES(?,?,?,?,?,?,?,?,0,?) ON CONFLICT DO NOTHING""",
            (*_scope(r), kind, phase, pk, ts, now),
        )
        if not cursor.rowcount:
            return
        eid = cursor.lastrowid
        due = proposed = offered = None
    if phase == "accepted" and (
        not match
        or match["phase"] not in ("proposed", "tentative", "reschedule", "requested")
        or actor != "owner"
        or offered != "peer"
    ):
        return
    db.executemany(
        """INSERT OR IGNORE INTO social_event_sources SELECT msg_pk,? FROM social_inputs
          WHERE msg_pk=? AND valid=1 AND person_id=? AND account_id=? AND chat_id=? AND bound_ms=?""",
        [(eid, source, *_scope(r)) for source in fact["evidence"]],
    )
    if match and (
        phase == "mention" or (match["phase"] == "accepted" and phase in ("accepted", "proposed"))
    ):
        return
    if phase in ("proposed", "requested", "reschedule"):
        proposed = at if phase == "reschedule" else at or proposed
        offered = actor
    elif phase == "accepted":
        if at and at != proposed:
            phase, proposed, offered = "reschedule", at, actor
        else:
            due, proposed = proposed, None
    elif phase in ("cancelled", "declined", "completed"):
        proposed = None
    if match and (phase, due, proposed, offered) == tuple(
        match[k] for k in ("phase", "due_ms", "proposed_ms", "proposer")
    ):
        return
    _revise(db, eid, pk, phase, due, proposed, offered, ts, now)
    if kind == "game" and phase == "accepted" and due and due > now:
        origin = _input(db, match["origin"])
        g = _grant(db, r, now, "game.create")
        if (
            g
            and origin["game_id"] == g["id"]
            and origin["valid"]
            and not social_grants.quiet(g, due, "game.create")
        ):
            _effect(db, r, "game.create", g["id"], now, event=eid, due=due)


# A partial timeline can contain the answer before its antecedent. Check
# the same barriers both before inference and before committing its result.
READY = """EXISTS(SELECT 1 FROM chats c JOIN accounts a USING(account_id)
    WHERE c.id=i.chat_id AND c.account_id=i.account_id AND c.catchup IS NULL
    AND c.error IS NULL AND a.error IS NULL)
    AND NOT EXISTS(SELECT 1 FROM social_poll_pending p WHERE p.account_id=i.account_id
    AND p.chat_id=i.chat_id)"""


def _checked_context(db, row, now):
    """Isolate stale triggers at claim and commit, including pre-upgrade repairs."""
    pk = row["msg_pk"]
    if social_buffer.enabled(db) and not social_buffer.can_analyze(db, pk, now):
        # A promotion cannot retroactively grant inference for old ordinary messages.
        db.execute(
            """UPDATE social_inputs SET state='local',lease=0,engine='local'
            WHERE msg_pk=? AND state IN ('queued','running','buffered')""",
            (pk,),
        )
        return None
    if _current(db, row):
        events = _events(db, row)
        try:
            return social_context.build(db, pk, events), social_context.history_info(db, pk)
        except ValueError:
            # The trigger no longer qualifies for this bound conversation.
            # Database errors still propagate so a busy archive can be retried.
            pass
    db.execute("UPDATE social_inputs SET state='ignored',valid=0,dirty=1,lease=0 WHERE msg_pk=?", (pk,))
    return None


def analyze_one(db, *, clock=milliseconds, extract=None, propose=None, replay=False):
    """Claim one verified trigger. No database lock spans either inference stage."""

    now = clock()
    if replay and db.execute("PRAGMA database_list").fetchone()[2]:
        raise ValueError("Replay requires isolated memory")
    query = f"""SELECT i.* FROM social_inputs i WHERE i.valid=1 AND i.ts<=? AND {READY}
        AND (i.state='queued' OR (i.state='running' AND i.lease<=?))
        AND NOT EXISTS (SELECT 1 FROM social_inputs j WHERE j.account_id=i.account_id
           AND j.chat_id=i.chat_id AND j.state='running' AND j.lease>?)
        ORDER BY i.ts,i.msg_pk LIMIT 1"""
    if not db.execute(query, (now, now, now)).fetchone():
        return False
    with transaction(db):
        r = db.execute(query, (now, now, now)).fetchone()
        if not r:
            return False
        pk = r["msg_pk"]
        snapshot = _checked_context(db, r, now)
        if snapshot is None:
            return True
        payload, history = snapshot
        db.execute(
            "UPDATE social_inputs SET state='running',attempts=attempts+1,lease=? WHERE msg_pk=?",
            (now + 240_000, pk),
        )
    try:
        facts = social_context.validate(payload, (extract or social_context.extract)(payload))
        engine = "model" if extract is None else "fixture"
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        # No raw model response or message text in logs. Local fallback is fact-only.
        facts = social_context.fallback(payload)
        engine = "fallback"
    fact_engine = engine
    if social_buffer.role_enabled(db) and not replay:
        # Inference may take a while. Check for a changed grant, evidence or lease
        # before forwarding any part of this context to the second model.
        with transaction(db):
            live = _input(db, pk)
            if live["state"] != "running" or live["attempts"] != r["attempts"] + 1:
                return True
            checked = clock()
            current = _checked_context(db, live, checked)
            if current is None:
                return True
            if (
                live["lease"] <= checked
                or current != snapshot
                or not db.execute(
                    f"SELECT 1 FROM social_inputs i WHERE i.msg_pk=? AND {READY}", (pk,)
                ).fetchone()
            ):
                db.execute("UPDATE social_inputs SET state='queued',lease=0 WHERE msg_pk=?", (pk,))
                return True
    try:
        if engine == "fallback" or not payload["messages"][-1]["text"]:
            plan = social_plan.fallback(payload, facts)
            engine = "fallback" if engine == "fallback" else "filtered"
        elif extract is not None and propose is None:
            # Deterministic fixtures must never touch a configured cloud adapter.
            plan = social_plan.fallback(payload, facts)
        else:
            plan = social_plan.validate(payload, facts, (propose or social_plan.propose)(payload, facts))
            if plan == social_plan.fallback(payload, facts):
                engine = "fallback"
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        RecursionError,
        OverflowError,
    ):
        plan = social_plan.fallback(payload, facts)
        engine = "fallback"
    now = clock()
    with transaction(db):
        live = _input(db, pk)
        if live["state"] != "running" or live["attempts"] != r["attempts"] + 1:
            return True
        if not db.execute(
            f"SELECT 1 FROM social_inputs i WHERE i.msg_pk=? AND {READY}", (pk,)
        ).fetchone():
            db.execute("UPDATE social_inputs SET state='queued' WHERE msg_pk=?", (pk,))
            return True
        current = _checked_context(db, live, now)
        if current is None:
            return True
        if current != snapshot:
            db.execute("UPDATE social_inputs SET state='queued' WHERE msg_pk=?", (pk,))
        else:
            for fact in facts:
                _apply(db, live, fact, now)
            if not replay and social_buffer.role_enabled(db):
                for eid, grant, due in social_leader.assignment(
                    db, live, payload, facts, plan, engine, fact_engine, now
                ):
                    _effect(
                        db,
                        live,
                        social_leader.CAP,
                        grant["id"],
                        now,
                        event=eid,
                        due=due or social_apple.alarm(db, now),
                    )
                    if due and grant["execution"] == "apple":
                        plan = {**plan, "report": "deadline"}
            social_audit.record(
                db,
                live,
                payload,
                facts,
                plan,
                engine,
                now,
                mode="replay" if replay else "live",
                history=history,
                fact_engine=fact_engine,
            )
            db.execute("UPDATE social_inputs SET state='done',engine=? WHERE msg_pk=?", (engine, pk))
            if not replay and social_buffer.enabled(db) and fact_engine in {"model", "fixture"}:
                social_buffer.analyzed(db, live["person_id"], live["ts"], pk, now)
    return True


def _dispatch(db, item, now):
    cap = item["capability"]
    r = _input(db, item["source_pk"])
    g = _grant(db, r, now, cap)
    if not g or g["id"] != item["grant_id"]:
        return "blocked"
    if cap == social_leader.CAP:
        decision = social_leader.inspect(db, item, r, now)
        if decision != "ready":
            return "waiting" if decision == "wait" else decision
    if cap == "game.create":
        event = db.execute("SELECT * FROM social_events WHERE id=?", (item["event_id"],)).fetchone()
        if event["phase"] != "accepted" or event["due_ms"] != item["due_ms"] or item["due_ms"] <= now:
            return "review"
        if db.execute(
            f"""SELECT 1 FROM social_inputs WHERE {SCOPE} AND state IN ('buffered','queued','running')""",
            _scope(r),
        ).fetchone():
            return "waiting"
    elif (
        cap == "reply.complete"
        and not db.execute(
            """SELECT 1 FROM social_effects WHERE id=? AND window_id=?
                  AND capability='reply.create' AND state IN ('simulated','created')""",
            (item["original_id"], item["window_id"]),
        ).fetchone()
    ):
        return "review"
    buffered = social_buffer.enabled(db)
    if (not buffered or cap == "game.create") and now - item["created_ms"] > 15 * MINUTE:
        return "expired"
    barrier = r["ts"]
    if cap == "reply.create" and social_buffer.enabled(db):
        barrier = db.execute(
            "SELECT due_ms FROM social_windows WHERE id=?", (item["window_id"],)
        ).fetchone()[0]
        if now < barrier:
            return "waiting"
        if now > barrier + 15 * MINUTE:
            return "expired"
    if buffered and cap == "reply.complete" and g["execution"] == "apple":
        # Reserve only the idempotent job. The Mac claim still requires a
        # fresh real head, the original receipt, the same binding and quota.
        binding = social_grants.apple_binding(db, g["id"])
        return social_apple.reserve(db, item, binding) if binding else "blocked"
    if not social_poll.fresh(db, r["account_id"], r["chat_id"], barrier, now):
        social_poll.request(db, r["account_id"], r["chat_id"], now)
        return "waiting"
    if g["execution"] == "apple":
        binding = social_grants.apple_binding(db, g["id"])
        return social_apple.reserve(db, item, binding) if binding else "blocked"
    day = datetime.fromtimestamp(now / 1000, ZONE).date().isoformat()
    used = db.execute(
        "SELECT count(*) FROM social_effects WHERE grant_id=? AND charged_day=?", (g["id"], day)
    ).fetchone()[0]
    if used >= g["daily_cap"]:
        return "quota"
    db.execute("UPDATE social_effects SET charged_day=? WHERE id=?", (day, item["id"]))
    return "simulated"


def _late_replies(db, now):
    # An owner reply can race the Mac receipt. Preserve it until we know
    # that the exact reminder was created and is eligible for completion.
    for item in db.execute("""SELECT e.id,e.grant_id,e.window_id,w.reply_pk FROM social_effects e
        JOIN social_windows w ON w.id=e.window_id
        JOIN social_apple_jobs j ON j.effect_id=e.id AND j.receipt='created'
        WHERE e.state='created' AND e.capability='reply.create' AND w.state='answered'
        AND NOT EXISTS(SELECT 1 FROM social_effects c WHERE c.original_id=e.id
                       AND c.capability='reply.complete')""").fetchall():
        reply = _input(db, item["reply_pk"])
        if (
            reply
            and reply["watch_id"] == item["grant_id"]
            and reply["ts"] <= now
            and (social_buffer.enabled(db) or now <= reply["ts"] + 15 * MINUTE)
            and _grant(db, reply, now, "reply.complete")
        ):
            _effect(
                db,
                reply,
                "reply.complete",
                item["grant_id"],
                now,
                window=item["window_id"],
                original=item["id"],
            )


def reconcile(db, now):
    """One serializable pass. Owner replies and withdrawals always win over timers."""
    with transaction(db):
        buffered = social_buffer.enabled(db)
        social_apple.sync(db, now)
        stale = db.execute(
            f"""SELECT * FROM social_events WHERE {ACTIVE}
            AND coalesce(proposed_ms,due_ms,last_ts)+?<?""",
            (24 * 60 * MINUTE, now),
        ).fetchall()
        for row in stale:
            _revise(
                db, row["id"], row["origin"], "expired", row["due_ms"], None, None, row["last_ts"], now
            )
        changes = db.execute("SELECT * FROM social_inputs WHERE dirty=1 AND ts<=?", (now,)).fetchall()
        for row in changes:
            if not row["valid"]:
                _invalidate(db, row["msg_pk"], now)
            db.execute("UPDATE social_inputs SET dirty=0 WHERE msg_pk=?", (row["msg_pk"],))
        for scope in dict.fromkeys(map(_scope, changes)):
            _windows(db, scope, now)
        if buffered:
            for r in changes:
                if r["state"] == "local":
                    social_buffer.record_local_audit(db, r, now)
        for w in db.execute("SELECT * FROM social_windows WHERE state='open'").fetchall():
            first = _input(db, w["first_pk"])
            g = _grant(db, first, now, "reply.create")
            status = None
            if not g or g["id"] != w["grant_id"]:
                status = "blocked"
            elif now - w["due_ms"] > 15 * MINUTE:
                status = "expired"
            elif (
                buffered
                and now >= w["due_ms"]
                and social_buffer.has_unfinished(db, w["person_id"], w["id"])
            ):
                status = "merged"
            elif (
                buffered
                and now >= w["due_ms"]
                and not social_poll.fresh(db, w["account_id"], w["chat_id"], w["due_ms"], now)
            ):
                social_poll.request(db, w["account_id"], w["chat_id"], now)
            elif (
                now >= w["due_ms"]
                and social_poll.fresh(db, w["account_id"], w["chat_id"], w["due_ms"], now)
                and not social_grants.quiet(g, social_apple.alarm(db, now), "reply.create")
            ):
                _effect(
                    db,
                    first,
                    "reply.create",
                    g["id"],
                    now,
                    window=w["id"],
                    due=social_apple.alarm(db, now),
                )
                status = "notified"
            if status:
                db.execute(
                    "UPDATE social_windows SET state=?,updated_ms=? WHERE id=?", (status, now, w["id"])
                )
        _late_replies(db, now)
        for item in db.execute("SELECT * FROM social_effects WHERE state='waiting'").fetchall():
            status = _dispatch(db, item, now)
            if (
                status not in ("waiting", "simulated", "apple_pending")
                and item["capability"] == "reply.create"
            ):
                db.execute("UPDATE social_windows SET state=? WHERE id=?", (status, item["window_id"]))
            if status != "waiting":
                db.execute(
                    "UPDATE social_effects SET state=?,updated_ms=? WHERE id=?",
                    (status, now, item["id"]),
                )


def overview(db, person_id=None, limit=30):
    since = db.execute("SELECT value FROM meta WHERE key='social_context_since'").fetchone()
    result = {
        "automatic_writes": False,
        "enabled": bool(since),
        "poll": social_poll.stats(db),
        "events": [],
        "windows": [],
        "effects": [],
        "rules": [],
        "list": "社交",
        "mode": "simulation",
    }
    if not since:
        return result
    result["since_ms"] = int(since[0])
    automatic = social_grants.automatic_writes(db, milliseconds(), person_id)
    result.update(automatic_writes=automatic, mode="apple" if automatic else "simulation")
    if social_audit.enabled(db):
        result["audit"] = {
            "enabled": True,
            "path": "/audit",
            "history_minutes": 45,
            "max_messages": 20,
            "mode": "observe_before_authorization",
            "automatic_writes": automatic,
        }
        if person_id:
            result["audit"]["recent"] = social_audit.summaries(db, person_id, limit=min(10, limit))
    stamp = db.execute("SELECT value FROM meta WHERE key='social_context_heartbeat'").fetchone()
    result["worker_alive"] = bool(stamp and 0 <= milliseconds() - int(stamp[0]) < 30000)
    result["model"] = "gpt-6-luna"
    result["effort"] = "high"
    where = " WHERE x.person_id=?" if person_id else ""
    args = (person_id,) if person_id else ()
    for name, fields in (
        ("events", "kind,phase,due_ms,proposed_ms,revision"),
        ("windows", "state,due_ms,start_ms,grant_id"),
        ("effects", "capability,state,due_ms,alarm_ms,window_id,event_id,original_id,grant_id"),
    ):
        result[name] = [
            dict(row)
            for row in db.execute(
                f"""SELECT x.id,p.alias,x.person_id,x.updated_ms,{fields}
            FROM social_{name} x JOIN people p USING(person_id){where}
            ORDER BY x.updated_ms DESC,x.id DESC LIMIT ?""",
                (*args, max(1, min(100, limit))),
            )
        ]
    for e in result["events"]:
        e["history"] = [
            dict(h)
            for h in db.execute(
                """SELECT r.revision,r.phase,r.due_ms,r.proposed_ms,
            i.direction,i.ts,i.engine FROM social_revisions r JOIN social_inputs i USING(msg_pk)
            WHERE r.event_id=? ORDER BY r.revision DESC LIMIT 10""",
                (e["id"],),
            )
        ]
    has_jobs = db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_apple_jobs'").fetchone()
    for effect in result["effects"]:
        receipt = (
            has_jobs
            and db.execute(
                "SELECT receipt FROM social_apple_jobs WHERE effect_id=?", (effect["id"],)
            ).fetchone()
        )
        effect["receipt"] = receipt[0] if receipt else None
        effect["execution"] = (
            "apple" if receipt or social_grants.apple_binding(db, effect["grant_id"]) else "simulation"
        )
        if effect["capability"] == "reply.create":
            effect["completed_ms"] = db.execute(
                """SELECT updated_ms FROM social_effects
                 WHERE window_id=? AND original_id=? AND capability='reply.complete' AND state IN ('simulated','completed')""",
                (effect["window_id"], effect["id"]),
            ).fetchone()
            effect["completed_ms"] = effect["completed_ms"][0] if effect["completed_ms"] else None
        effect["title"] = (
            social_leader.title(db, effect["event_id"], effect["alias"])
            if effect["capability"] == social_leader.CAP
            else social_apple.title(effect["alias"], effect["capability"])
        )
    if person_id:
        result["rules"] = [
            {
                k: r[k]
                for k in (
                    "id",
                    "state",
                    "capabilities",
                    "version",
                    "wait_minutes",
                    "expires_ms",
                    "daily_cap",
                    "allow_night",
                    "execution",
                    "automatic_writes",
                    "requires_close_relation",
                    *(
                        ("role", "effective_wait_minutes", "effective_capabilities")
                        if "role" in r
                        else ()
                    ),
                )
            }
            for r in social_grants.overview(db, milliseconds())["grants"]
            if r["person_id"] == person_id and r["revoked_ms"] is None
        ]
    result["backlog"] = db.execute(
        "SELECT count(*) FROM social_inputs x"
        + where
        + (" AND " if where else " WHERE ")
        + "state IN ('buffered','queued','running')",
        args,
    ).fetchone()[0]
    return result


def serve(data, config):
    path = data / "archive.sqlite3"

    def run():
        with connect(path, write=True) as worker:
            return analyze_one(worker)

    with connect(path, write=True) as db, ThreadPoolExecutor(max_workers=1) as pool:
        if not db.execute("SELECT 1 FROM meta WHERE key='social_context_since'").fetchone():
            raise RuntimeError("Enable social context explicitly before starting")
        job = None
        heartbeat = 0
        while "WeChat" in (config / "networks").read_text().splitlines():
            try:
                now = milliseconds()
                if social_buffer.enabled(db):
                    social_scheduler.tick(db, now)
                reconcile(db, now)
                if now - heartbeat >= 10000:
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO meta VALUES ('social_context_heartbeat',?)",
                            (str(now),),
                        )
                    heartbeat = now
                if job is not None and job.done():
                    done, job = job, None
                    done.result()
                if (
                    job is None
                    and db.execute("""SELECT 1 FROM social_inputs WHERE state IN ('queued','running')
                        LIMIT 1""").fetchone()
                ):
                    job = pool.submit(run)
            except sqlite3.OperationalError:
                LOG.warning("Social context storage busy. Retrying.")
            time.sleep(1)
