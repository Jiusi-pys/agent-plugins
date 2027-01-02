"""Durable local check queues. Reads never certify network freshness or grant permission."""

import time

from . import social_buffer, social_grants
from .legacy_scheduler import has, signals, targets

__all__ = ["backlog", "enabled", "ensure", "signals", "summary", "targets", "tick", "wake"]

LABELS = ("紧急跟踪", "未结事务", "近期活跃", "普通空闲", "长期休眠")
INTERVALS = (30, 300, 1800, 3600, None)
WAITS = (1, 5, 30, 120, None)
WAIT_SQL = (
    "CASE priority "
    + " ".join(f"WHEN {p} THEN {wait * 1000}" for p, wait in enumerate(WAITS) if wait is not None)
    + " END"
)
MINUTE = 60_000
DAY = 86_400_000
ACTIVE = "phase NOT IN ('declined','cancelled','completed','review','expired')"


def enabled(db):
    return has(db, "social_db_schedule")


def ensure(db, now_ms):
    """Called by the owner of the context enable transaction, after social_inputs and timers."""
    first = not enabled(db)
    db.execute(f"""CREATE TABLE IF NOT EXISTS social_db_schedule(
        account_id TEXT NOT NULL,chat_id TEXT NOT NULL,person_id TEXT NOT NULL,
        bound_ms INTEGER NOT NULL,priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 4),
        reason TEXT NOT NULL,next_poll_ms INTEGER,deadline_ms INTEGER,queued_ms INTEGER,
        last_checked_ms INTEGER,last_wait_ms INTEGER,dirty INTEGER NOT NULL DEFAULT 0,
        alarm_ms INTEGER,target_ms INTEGER GENERATED ALWAYS AS (queued_ms+{WAIT_SQL}) VIRTUAL,
        PRIMARY KEY(account_id,chat_id),FOREIGN KEY(account_id,chat_id) REFERENCES chats ON DELETE CASCADE,
        CHECK(priority!=4 OR (queued_ms IS NULL AND next_poll_ms IS NULL))) WITHOUT ROWID""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_due ON social_db_schedule(next_poll_ms)
                WHERE queued_ms IS NULL AND next_poll_ms IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_alarm ON social_db_schedule(alarm_ms)
                WHERE alarm_ms IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_ready ON social_db_schedule(priority,queued_ms)
                WHERE queued_ms IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_recalculate ON social_db_schedule(dirty)
                WHERE dirty=1""")
    db.execute("CREATE INDEX IF NOT EXISTS local_person ON social_db_schedule(person_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS social_db_checks(
        id INTEGER PRIMARY KEY,person_id TEXT NOT NULL,priority INTEGER NOT NULL,
        reason TEXT NOT NULL,at_ms INTEGER NOT NULL,wait_ms INTEGER NOT NULL,
        duration_ms INTEGER NOT NULL,analysis_queued INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS local_history ON social_db_checks(at_ms)")
    db.execute("""CREATE INDEX IF NOT EXISTS local_buffered ON social_inputs(account_id,chat_id,ts)
        WHERE state='buffered'""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_analyzing ON social_inputs(account_id,chat_id)
        WHERE valid=1 AND state IN ('queued','running')""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_effects ON social_effects(person_id,source_pk)
        WHERE state IN ('waiting','apple_pending','apple_sent')""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_open_events ON social_events(account_id,chat_id)
        WHERE phase NOT IN ('declined','cancelled','completed','review','expired')""")
    db.execute("""CREATE INDEX IF NOT EXISTS local_followups ON followups(account_id,chat_id)
        WHERE state='pending' AND stage='active'""")
    db.execute("""CREATE INDEX IF NOT EXISTS schedule_peer ON messages(account_id,chat_id,sender_id)
        WHERE deleted=0 AND is_sender=0""")
    # Membership changes signal a single roster pass. Do not rescan idle contacts on each tick.
    for table in ("person_tags", "identities", "chats", "accounts"):
        for verb in ("INSERT", "DELETE", "UPDATE"):
            clause = ""
            if table == "chats" and verb == "UPDATE":
                clause = "WHEN OLD.active IS NOT NEW.active OR OLD.kind IS NOT NEW.kind"
            if table == "accounts" and verb == "UPDATE":
                clause = "WHEN OLD.network IS NOT NEW.network"
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS refresh_db_roster_{table}_{verb}
                AFTER {verb} ON {table} {clause} BEGIN
                INSERT INTO meta(key,value) VALUES('db_roster_dirty','1')
                    ON CONFLICT(key) DO UPDATE SET value='1';
                END""")
    # A tag change can affect the cadence without changing a chat's owner.
    for verb, refs in (
        ("INSERT", "NEW.person_id"),
        ("DELETE", "OLD.person_id"),
        ("UPDATE", "OLD.person_id,NEW.person_id"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS refresh_db_role_{verb}
            AFTER {verb} ON person_tags BEGIN
            UPDATE social_db_schedule SET dirty=1 WHERE person_id IN ({refs});
            END""")
    if has(db, "social_role_grants"):
        for verb, ref in (("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE", "NEW")):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS refresh_db_role_grant_{verb}
                AFTER {verb} ON social_role_grants BEGIN
                UPDATE social_db_schedule SET dirty=1 WHERE person_id=(
                    SELECT person_id FROM social_grants WHERE id={ref}.grant_id);
                END""")
    # Lifecycle state may change after the new-message check, e.g. following a Mac receipt.
    for table in ("social_windows", "social_events", "followups", "social_effects", "social_grants"):
        for verb, ref in (("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE", "NEW")):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS refresh_db_queue_{table}_{verb}
                AFTER {verb} ON {table} BEGIN
                UPDATE social_db_schedule SET dirty=1 WHERE person_id={ref}.person_id;
                END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS refresh_db_queue_input AFTER UPDATE OF state ON social_inputs
        WHEN OLD.state IN ('queued','running') AND NEW.state NOT IN ('queued','running')
        BEGIN UPDATE social_db_schedule SET dirty=1 WHERE person_id=OLD.person_id; END""")
    db.execute("INSERT OR IGNORE INTO meta VALUES('db_queue_since',?)", (str(now_ms),))
    # Re-evaluate existing slots once at role installation, without consuming
    # notifications or manufacturing new checks for previously active chats.
    roles = social_buffer.role_enabled(db)
    if first or roles:
        _roster(db, now_ms, refresh=roles)


def _binding(db, key):
    peer = """SELECT sender_id FROM messages INDEXED BY schedule_peer
        WHERE account_id=c.account_id AND chat_id=c.id AND deleted=0 AND is_sender=0
        AND coalesce(kind,'') NOT IN ('NOTICE','REACTION') ORDER BY sender_id"""
    row = db.execute(
        f"""SELECT i.person_id,i.enabled_since_ms FROM chats c
        JOIN accounts a USING(account_id)
        JOIN identities i ON i.account_id=c.account_id AND i.sender_id=({peer} ASC LIMIT 1)
        AND i.sender_id=({peer} DESC LIMIT 1)
        WHERE c.account_id=? AND c.id=? AND c.active=1 AND c.kind='single' AND a.network='WeChat'
        """,
        key,
    ).fetchone()
    if row and social_buffer.mode(db, row[0]) in ("close", "review", "family", "important", "leader"):
        return tuple(row)
    return None


def _register(db, key, binding):
    old = db.execute(
        "SELECT person_id,bound_ms FROM social_db_schedule WHERE account_id=? AND chat_id=?", key
    ).fetchone()
    if old and tuple(old) == binding:
        return False
    if old:
        # A dropped scope must not revive buffered inputs if its tags are restored.
        db.execute(
            """UPDATE social_inputs SET state='ignored',valid=0,dirty=1
            WHERE account_id=? AND chat_id=? AND person_id=? AND bound_ms=? AND state='buffered'""",
            (*key, *old),
        )
        db.execute("DELETE FROM social_db_schedule WHERE account_id=? AND chat_id=?", key)
    if binding:
        db.execute(
            """INSERT INTO social_db_schedule(account_id,chat_id,person_id,bound_ms,
            priority,reason,dirty) VALUES(?,?,?,?,4,'长期休眠',1)""",
            (*key, *binding),
        )
    return True


def _roster(db, now, *, refresh=False):
    scopes = targets(db)
    previous = set(map(tuple, db.execute("SELECT account_id,chat_id FROM social_db_schedule")))
    for key in previous - scopes.keys():
        _register(db, key, None)
    for key in scopes:
        binding = _binding(db, key)
        changed = _register(db, key, binding)
        if binding and (changed or refresh):
            _schedule(db, key, binding, now)
    db.execute("DELETE FROM meta WHERE key='db_roster_dirty'")


def wake(db, account_id, chat_id, now_ms):
    """Inside the message transaction. Coalesce checks, never coalesce messages."""
    if not enabled(db):
        return False
    key = (account_id, chat_id)
    owner = _binding(db, key)
    _register(db, key, owner)
    if not owner:
        return False
    db.execute(
        """UPDATE social_db_schedule SET priority=0,reason='新消息入库',
        queued_ms=coalesce(queued_ms,?),next_poll_ms=?,alarm_ms=NULL
        WHERE account_id=? AND chat_id=?""",
        (now_ms, now_ms, *key),
    )
    return True


def _periodic(db, key, person, now):
    # The label alone does not authorize high-frequency processing.
    return not social_buffer.role_enabled(db) or social_buffer.leader_enabled(db, person, *key, now)


def _policy(db, key, binding, now):
    """Inspect indexed work for this one bound conversation, not the global archive."""
    person, bound = binding
    scope = (*key, person, bound)
    periodic = _periodic(db, key, person, now)
    urgent = deadline = None
    if db.execute(
        """SELECT 1 FROM social_effects e JOIN social_inputs i ON e.source_pk=i.msg_pk
       WHERE e.person_id=? AND i.account_id=? AND i.chat_id=? AND i.person_id=? AND i.bound_ms=? AND i.valid=1
       AND e.state IN ('waiting','apple_pending','apple_sent') LIMIT 1""",
        (person, *scope),
    ).fetchone():
        urgent = "待执行或核对回执"
    window = db.execute(
        """SELECT state,due_ms,id,grant_id FROM social_windows
        WHERE account_id=? AND chat_id=? AND person_id=? AND bound_ms=?
        AND state IN ('open','notified')""",
        scope,
    ).fetchone()
    if window:
        state, due, wid, gid = window
        if state == "open":
            urgent, deadline = "未回复计时", due
        elif (
            (rule := social_grants.resolve(db, person, *key, now, now, "reply.complete"))
            and rule["id"] == gid
            and db.execute(
                """SELECT 1 FROM social_effects
            WHERE window_id=? AND capability='reply.create' AND state IN ('created','simulated')""",
                (wid,),
            ).fetchone()
        ):
            urgent = urgent or "待勾选回复提醒"
    if (
        periodic
        and db.execute(
            """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=?
          AND person_id=? AND bound_ms=? AND valid=1 AND state IN ('queued','running')
          LIMIT 1""",
            scope,
        ).fetchone()
    ):
        urgent = urgent or "等待分析结果"
    waiting = False
    for phase, due, last in db.execute(
        f"""SELECT phase,due_ms,last_ts FROM social_events
        WHERE account_id=? AND chat_id=? AND person_id=? AND bound_ms=? AND {ACTIVE}
        AND (last_ts>? OR due_ms>?)""",
        (*scope, now - DAY, now - MINUTE),
    ):
        if due and due > now - MINUTE:
            deadline = min(deadline or due, due)
        if last > now - DAY and not (phase == "accepted" and due):
            waiting = True
    for kind, due, opened in db.execute(
        """SELECT kind,wake_ms,opened_ms FROM followups
        WHERE account_id=? AND chat_id=? AND person_id=? AND state='pending'
        AND stage='active'""",
        (*key, person),
    ):
        if due and due > now - MINUTE:
            deadline = min(deadline or due, due)
        if opened > now - DAY:
            if kind == "reply":
                urgent = urgent or "本地待回复"
            if not due:
                waiting = True
    if urgent:
        return 0, urgent, deadline
    if deadline and deadline <= now + MINUTE:
        return 0, "约定临近", deadline
    if not periodic:
        # Activity or a loose event alone must not restart periodic checks.
        # A specific future deadline retains a one-shot alarm in the sleep slot.
        return 4, "等待约定" if deadline else "仅在新消息或计时到达时检查", deadline
    if waiting:
        return 1, "未结事件", deadline
    last = db.execute(
        """SELECT ts FROM messages WHERE account_id=? AND chat_id=? AND deleted=0
        ORDER BY ts DESC,id DESC LIMIT 1""",
        key,
    ).fetchone()
    age = now - last[0] if last else 7 * DAY
    p = 2 if age < 15 * MINUTE else 3 if age < 7 * DAY else 4
    return p, "等待约定" if deadline else LABELS[p], deadline


def _schedule(db, key, binding, now, *, checked=False):
    p, reason, due = _policy(db, key, binding, now)
    alarm = None
    if due and due > now:
        alarm = due - MINUTE if due > now + MINUTE else due
    interval = INTERVALS[p]
    when = now + interval * 1000 if interval else None
    if not checked:
        existing = db.execute(
            """SELECT queued_ms,priority,next_poll_ms FROM social_db_schedule
            WHERE account_id=? AND chat_id=?""",
            key,
        ).fetchone()
        # Cancel obsolete periodic work on a downgrade. Keep a P0 wake,
        # including an in-flight buffered input requiring a policy check.
        if existing[0] is not None and (
            existing[1] == 0 or p != 4 or not social_buffer.role_enabled(db)
        ):
            db.execute("UPDATE social_db_schedule SET dirty=0 WHERE account_id=? AND chat_id=?", key)
            return
        if p == existing[1]:
            when = existing[2]
    db.execute(
        """UPDATE social_db_schedule SET priority=?,reason=?,deadline_ms=?,alarm_ms=?,
       next_poll_ms=?,queued_ms=NULL,dirty=0 WHERE account_id=? AND chat_id=?""",
        (p, reason, due, alarm, when, *key),
    )


def _admit(db, key, owner, since, now):
    """The per-message claim is authoritative across equal timestamps and late arrivals."""
    person, bound = owner
    if not social_buffer.enabled(db):
        return 0
    rows = db.execute(
        """SELECT i.msg_pk,i.ts,i.valid,i.person_id,i.bound_ms,m.deleted,m.edited_at,
         p.mode,p.received_ms,
         EXISTS(SELECT 1 FROM social_audits a WHERE a.msg_pk=i.msg_pk AND a.mode='live')
        FROM social_inputs i JOIN messages m USING(msg_pk,account_id,chat_id,ts)
        LEFT JOIN social_local_policy p USING(msg_pk)
        WHERE i.account_id=? AND i.chat_id=? AND i.state='buffered' ORDER BY i.ts,i.msg_pk""",
        key,
    ).fetchall()
    if not rows:
        return 0
    progress = social_buffer.progress(db, person)
    latest = (progress["latest_message_ms"] or 0, progress["latest_pk"] or 0)
    frontier = (progress["last_analyzed_message_ms"] or 0, progress["analyzed_pk"] or 0)
    queued = 0
    for pk, ts, valid, uid, stamp, deleted, edited, frozen, received, audited in rows:
        if (
            not valid
            or deleted
            or edited
            or uid != person
            or bound != stamp
            or ts < max(bound, since)
            or received is None
            or received < since
            or (ts, pk) > latest
        ):
            db.execute(
                """UPDATE social_inputs SET state='ignored',valid=0,dirty=1
                WHERE msg_pk=? AND state='buffered'""",
                (pk,),
            )
            continue
        # A late or equal-time input behind the frontier may be unseen. A live
        # audit proves prior processing, independently of arrival order.
        if audited or (ts, pk) == frontier:
            state = "done"
        elif frozen != "close" or not social_buffer.can_analyze(db, pk, now):
            state = "local"
        else:
            state = "queued"
            queued += 1
        db.execute("UPDATE social_inputs SET state=? WHERE msg_pk=? AND state='buffered'", (state, pk))
    return queued


def _check(db, row, now, since):
    start = time.monotonic()
    a, c, person, bound, p, reason, queued_ms = row
    key = a, c
    owner = _binding(db, key)
    if owner != (person, bound):
        _register(db, key, owner)
        return
    queued = _admit(db, key, owner, since, now)
    _schedule(db, key, owner, now, checked=True)
    wait = max(0, now - queued_ms)
    db.execute(
        """UPDATE social_db_schedule SET last_checked_ms=?,last_wait_ms=?
        WHERE account_id=? AND chat_id=?""",
        (now, wait, *key),
    )
    elapsed = round((time.monotonic() - start) * 1000)
    db.execute(
        """INSERT INTO social_db_checks(person_id,priority,reason,at_ms,wait_ms,duration_ms,
        analysis_queued) VALUES(?,?,?,?,?,?,?)""",
        (person, p, reason, now, wait, elapsed, queued),
    )


def _due(db, now):
    return bool(
        db.execute(
            """SELECT 1 FROM meta WHERE key='db_roster_dirty'
        UNION ALL SELECT 1 FROM social_db_schedule WHERE queued_ms IS NOT NULL
        UNION ALL SELECT 1 FROM social_db_schedule WHERE next_poll_ms<=? AND queued_ms IS NULL
        UNION ALL SELECT 1 FROM social_db_schedule WHERE dirty=1
        UNION ALL SELECT 1 FROM social_db_schedule WHERE alarm_ms<=? LIMIT 1""",
            (now, now),
        ).fetchone()
    )


def _tick(db, now, limit):
    if db.execute("SELECT 1 FROM meta WHERE key='db_roster_dirty'").fetchone():
        _roster(db, now)
    since = int(db.execute("SELECT value FROM meta WHERE key='db_queue_since'").fetchone()[0])
    for a, c, person, bound in db.execute(
        """SELECT account_id,chat_id,person_id,bound_ms
            FROM social_db_schedule WHERE dirty=1 LIMIT ?""",
        (limit,),
    ).fetchall():
        _schedule(db, (a, c), (person, bound), now)
    # Hard deadlines and event notifications bypass periodic waits. A sleep slot
    # carries no polling interval, but an explicit appointment can still wake it.
    db.execute(
        """UPDATE social_db_schedule SET priority=0,reason='约定或计时到期',
        next_poll_ms=?,queued_ms=coalesce(queued_ms,alarm_ms),alarm_ms=NULL WHERE alarm_ms<=?""",
        (now, now),
    )
    db.execute(
        """UPDATE social_db_schedule SET queued_ms=next_poll_ms
        WHERE queued_ms IS NULL AND next_poll_ms<=?""",
        (now,),
    )
    rows = db.execute(
        """SELECT account_id,chat_id,person_id,bound_ms,priority,reason,queued_ms
        FROM social_db_schedule WHERE queued_ms IS NOT NULL
        ORDER BY CASE WHEN target_ms<=? THEN -1 ELSE priority END,target_ms,queued_ms LIMIT ?""",
        (now, limit),
    ).fetchall()
    for row in rows:
        _check(db, row, now, since)
    db.execute("DELETE FROM social_db_checks WHERE at_ms<?", (now - DAY,))
    return len(rows)


def tick(db, now_ms, *, limit=128):
    """Single short transaction; a crash rolls back checks, input claims and cursors together."""
    if limit <= 0 or not enabled(db) or not _due(db, now_ms):
        return 0
    if db.in_transaction:
        return _tick(db, now_ms, limit)
    with db:
        db.execute("BEGIN IMMEDIATE")
        return _tick(db, now_ms, limit)


def backlog(db, now):
    if not enabled(db):
        return 0, 0
    return tuple(
        db.execute(
            """SELECT count(*),count(*) FILTER(WHERE target_ms<=?)
        FROM social_db_schedule WHERE queued_ms IS NOT NULL""",
            (now,),
        ).fetchone()
    )


def summary(db, person_id, private, now, stats):
    """Only authenticated local console callers get contact names and recent checks."""
    queues = [
        {
            "priority": f"P{p}",
            "label": label,
            "interval_seconds": INTERVALS[p],
            "wait_seconds": WAITS[p],
            "tracked": 0,
            "queued": 0,
            "overdue": 0,
            "oldest_wait_ms": 0,
            "checks_hour": 0,
        }
        for p, label in enumerate(LABELS)
    ]
    result = {
        "strategy": "database",
        "source": "sqlite",
        "enabled": enabled(db),
        "online": stats.get("online", False),
        "now_ms": now,
        "tracked": 0,
        "fresh": stats.get("verified", 0),
        "queued": 0,
        "overdue": 0,
        "checks_hour": 0,
        "errors_hour": 0,
        "avg_wait_ms": 0,
        "max_wait_ms": 0,
        "avg_duration_ms": 0,
        "analysis_queued_hour": 0,
        "checks_saved_pct": None,
        "queues": queues,
    }
    if private:
        result.update(rows=[], recent=[])
    if person_id is not None:
        result["personal"] = None
    if not result["enabled"]:
        return result
    for p, count, queued, overdue, first in db.execute(
        """SELECT priority,count(*),count(queued_ms),
        count(*) FILTER(WHERE target_ms<=?),min(queued_ms) FROM social_db_schedule GROUP BY priority""",
        (now,),
    ):
        q = queues[p]
        for k, v in (("tracked", count), ("queued", queued), ("overdue", overdue)):
            q[k] = v
            result[k] += v
        q["oldest_wait_ms"] = max(0, now - (first or now))
    total_wait = total_duration = 0
    for p, count, wait, longest, duration, analysis in db.execute(
        """SELECT priority,count(*),sum(wait_ms),
        max(wait_ms),sum(duration_ms),sum(analysis_queued) FROM social_db_checks
        WHERE at_ms BETWEEN ? AND ? GROUP BY priority""",
        (now - 3600000, now),
    ):
        queues[p]["checks_hour"] = count
        result["checks_hour"] += count
        result["analysis_queued_hour"] += analysis
        result["max_wait_ms"] = max(result["max_wait_ms"], longest)
        total_wait += wait
        total_duration += duration
    result["avg_wait_ms"] = round(total_wait / max(1, result["checks_hour"]))
    result["avg_duration_ms"] = round(total_duration / max(1, result["checks_hour"]))
    if private or person_id is not None:
        sql = """SELECT alias,person_id,priority,reason,last_checked_ms,next_poll_ms,deadline_ms,
            queued_ms,last_wait_ms,account_id,chat_id FROM social_db_schedule JOIN people USING(person_id)"""
        params = ()
        if person_id is not None:
            sql += " WHERE person_id=?"
            params = (person_id,)
        for alias, person, p, reason, last, due, deadline, queued, wait, account, chat in db.execute(
            sql + " ORDER BY priority,next_poll_ms,alias", params
        ):
            elapsed = max(0, now - (queued or now))
            progress = social_buffer.progress(db, person)
            row = {
                "priority": f"P{p}",
                "reason": reason,
                "interval_seconds": INTERVALS[p],
                "wait_seconds": WAITS[p],
                "last_checked_ms": last,
                "next_poll_ms": due,
                "deadline_ms": deadline,
                "queued_ms": queued,
                "waiting_ms": elapsed,
                "last_wait_ms": wait,
                "status": "sleeping" if p == 4 else "queued" if queued is not None else "scheduled",
                "overdue": queued is not None and elapsed >= WAITS[p] * 1000,
                "latest_message_ms": progress.get("latest_message_ms"),
                "last_analyzed_ms": progress.get("last_analyzed_ms"),
                "last_analyzed_message_ms": progress.get("last_analyzed_message_ms"),
                "mode": progress.get("mode"),
                "analysis_state": progress.get("analysis_state"),
            }
            if row["mode"] == "leader":
                row["leader_allowed"] = bool(
                    social_buffer.leader_enabled(db, person, account, chat, now)
                )
            if private:
                result["rows"].append(dict(row, alias=alias, person_id=person))
            if person_id and result["personal"] is None:
                result["personal"] = row
    if private:
        result["recent"] = [
            {
                "alias": name,
                "priority": f"P{p}",
                "reason": reason,
                "at_ms": ts,
                "wait_ms": wait,
                "duration_ms": duration,
                "analysis_queued": analysis,
                "result": "ok",
            }
            for name, p, reason, ts, wait, duration, analysis in db.execute("""SELECT alias,priority,reason,
            at_ms,social_db_checks.wait_ms,duration_ms,analysis_queued
            FROM social_db_checks JOIN people USING(person_id) ORDER BY id DESC LIMIT 40""")
        ]
    return result
