"""Single-reader durable private-chat check queues. No authority to run actions."""

import time
from dataclasses import dataclass
from zlib import crc32

from . import social_grants
from .followup_rules import TRIAGE_EXCLUSIONS

# Interval between checks and target time to START an eligible check are independent.
LABELS = ("即时处理", "紧急跟踪", "事件跟踪", "近期活跃", "普通空闲", "长期休眠")
INTERVALS = (0, 15, 30, 120, 900, 3600)
WAITS = (1, 3, 8, 30, 120, 300)
WAIT_SQL = "CASE lane " + " ".join(f"WHEN {n} THEN {sec * 1000}" for n, sec in enumerate(WAITS)) + " END"
DAY = 86_400_000
MINUTE = 60_000
ACTIVE = "phase NOT IN ('declined','cancelled','completed','review','expired')"


def ensure(db):
    # New tables only. Keep existing poll certificates, grants and timers untouched.
    db.execute("""CREATE TABLE IF NOT EXISTS social_schedule(
        account_id TEXT NOT NULL,chat_id TEXT NOT NULL,person_id TEXT NOT NULL,
        priority INTEGER NOT NULL CHECK(priority BETWEEN 1 AND 5),reason TEXT NOT NULL,
        next_poll_ms INTEGER NOT NULL,deadline_ms INTEGER,urgent TEXT,queued_ms INTEGER,
        started_ms INTEGER,retry_ms INTEGER,last_wait_ms INTEGER,age_ms INTEGER,
        interrupted INTEGER NOT NULL DEFAULT 0,
        lane INTEGER GENERATED ALWAYS AS (CASE WHEN urgent IS NULL THEN priority ELSE 0 END) VIRTUAL,
        PRIMARY KEY(account_id,chat_id),
        FOREIGN KEY(account_id,chat_id) REFERENCES social_polls ON DELETE CASCADE) WITHOUT ROWID""")
    db.execute("""CREATE INDEX IF NOT EXISTS schedule_due ON social_schedule(next_poll_ms)
        WHERE queued_ms IS NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS schedule_age ON social_schedule(age_ms)
        WHERE age_ms IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS schedule_lane ON social_schedule(lane,queued_ms)
        WHERE queued_ms IS NOT NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_check_log(
        id INTEGER PRIMARY KEY,account_id TEXT NOT NULL,chat_id TEXT NOT NULL,
        person_id TEXT NOT NULL,priority INTEGER NOT NULL,reason TEXT NOT NULL,at_ms INTEGER NOT NULL,
        wait_ms INTEGER NOT NULL,duration_ms INTEGER NOT NULL,result TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS check_time ON social_check_log(at_ms)")
    db.execute("""CREATE INDEX IF NOT EXISTS schedule_peer ON messages(account_id,chat_id,sender_id)
        WHERE deleted=0 AND is_sender=0""")
    # A directory change can be the only evidence of a missed WS frame. Do not
    # let an Apple worker use the old certificate between catalog commit and enqueue.
    db.execute("""CREATE TRIGGER IF NOT EXISTS schedule_catalog_changed
        AFTER UPDATE OF last_activity,active,kind ON chats
        WHEN OLD.last_activity IS NOT NEW.last_activity OR OLD.active IS NOT NEW.active
          OR OLD.kind IS NOT NEW.kind
        BEGIN
          UPDATE social_polls SET checked_ms=NULL
          WHERE account_id=NEW.account_id AND chat_id=NEW.id;
          UPDATE social_schedule SET interrupted=1
          WHERE account_id=NEW.account_id AND chat_id=NEW.id AND started_ms IS NOT NULL;
        END""")
    if has(db, "social_events"):
        db.execute(f"""CREATE INDEX IF NOT EXISTS schedule_events ON social_events(phase,last_ts)
            WHERE {ACTIVE}""")


def has(db, name):
    return bool(
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()
    )


def targets(db):
    excluded = tuple(TRIAGE_EXCLUSIONS)
    peer = """SELECT sender_id FROM messages m INDEXED BY schedule_peer
            WHERE m.account_id=c.account_id AND m.chat_id=c.id AND m.deleted=0 AND m.is_sender=0
            AND coalesce(kind,'') NOT IN ('NOTICE','REACTION') ORDER BY sender_id"""
    # Compare the first and last sender, including NULL. Mixed/unknown identities
    # stay on the archive-only path, with no named scheduler entry.
    # Index seek per chat, including when history contains hundreds of thousands of messages.
    return {
        (a, c): pid
        for a, c, pid in db.execute(
            f"""
        SELECT c.account_id,c.id,i.person_id FROM chats c JOIN accounts a USING(account_id)
        JOIN identities i ON i.account_id=c.account_id AND i.sender_id=(
            {peer} ASC LIMIT 1) AND i.sender_id=({peer} DESC LIMIT 1)
        WHERE c.active=1 AND c.kind='single' AND a.network='WeChat'
        AND NOT EXISTS(SELECT 1 FROM person_tags t WHERE t.person_id=i.person_id
            AND t.tag_id IN ({",".join("?" for _ in excluded)}))""",
            excluded,
        )
    }


@dataclass(frozen=True)
class Signal:
    priority: int
    reason: str
    deadline: int | None = None
    barrier: int | None = None


def signals(db, now):
    """Combine concurrent work by earliest deadline and highest urgency. No tag ranking."""
    result = {}

    def add(a, c, priority, reason, deadline=None, barrier=None):
        previous = result.get((a, c))
        if previous:
            if previous.priority <= priority:
                priority, reason = previous.priority, previous.reason
            if previous.deadline is not None:
                deadline = min(deadline, previous.deadline) if deadline else previous.deadline
            if previous.barrier is not None:
                barrier = max(barrier or 0, previous.barrier)
        result[a, c] = Signal(priority, reason, deadline, barrier)

    if has(db, "social_windows"):
        for a, c, state, due in db.execute("""SELECT account_id,chat_id,state,due_ms
            FROM social_windows WHERE state IN ('open','notified')"""):
            if state == "open":
                add(a, c, 1, "未回复计时", due, due if due <= now else None)
        if has(db, "social_effects"):
            for a, c, person, gid in db.execute("""SELECT w.account_id,w.chat_id,w.person_id,w.grant_id
              FROM social_windows w JOIN social_effects e ON e.window_id=w.id
              WHERE w.state='notified' AND e.capability='reply.create'
              AND e.state IN ('created','simulated')"""):
                rule = social_grants.resolve(db, person, a, c, now, now, "reply.complete")
                if rule and rule["id"] == gid:
                    add(a, c, 1, "待勾选回复提醒")
    if has(db, "social_effects") and has(db, "social_inputs"):
        for a, c, ts in db.execute("""SELECT i.account_id,i.chat_id,i.ts FROM social_effects e
            JOIN social_inputs i ON i.msg_pk=e.source_pk WHERE e.state IN
            ('waiting','apple_pending','apple_sent') AND i.valid=1"""):
            add(a, c, 1, "待执行或核对回执", barrier=max(ts, now - 44_000))
    if has(db, "social_events"):
        for a, c, phase, due, last in db.execute(
            f"""SELECT account_id,chat_id,phase,due_ms,last_ts
            FROM social_events WHERE {ACTIVE} AND (last_ts>? OR due_ms>?)""",
            (now - DAY, now - MINUTE),
        ):
            if due and now - MINUTE < due <= now + MINUTE:
                add(a, c, 1, "约定临近", due, due if now >= due else due - MINUTE)
            elif phase == "accepted" and due:
                if due > now:
                    add(a, c, 6, "等待约定", due)
            elif last > now - DAY:
                add(a, c, 2, "未结事件", due)
    if has(db, "followups"):
        for a, c, kind, due, opened in db.execute("""SELECT account_id,chat_id,kind,wake_ms,opened_ms
            FROM followups WHERE state='pending' AND stage='active'"""):
            if due and now - MINUTE < due <= now + MINUTE:
                add(a, c, 1, "本地计时临近", due, due if now >= due else due - MINUTE)
            elif kind == "reply" and opened > now - DAY:
                add(a, c, 1, "本地待回复", due)
            elif opened > now - DAY and not due:
                add(a, c, 2, "本地未结事项")
    for a, c in db.execute("SELECT DISTINCT account_id,chat_id FROM social_poll_pending"):
        add(a, c, 1, "待核实消息变更")
    return result


def idle(db, key, now):
    last = db.execute(
        """SELECT ts FROM messages WHERE account_id=? AND chat_id=? AND deleted=0
        ORDER BY ts DESC,id DESC LIMIT 1""",
        key,
    ).fetchone()
    ts = min(now, last[0]) if last else 0
    if now - ts < 15 * MINUTE:
        return 3, LABELS[3], ts + 15 * MINUTE
    if now - ts < 7 * DAY:
        return 4, LABELS[4], ts + 7 * DAY
    return 5, LABELS[5], None


def enqueue(db, key, now, reason):
    db.execute(
        """UPDATE social_schedule SET urgent=?,next_poll_ms=max(?,coalesce(retry_ms,0)),
        queued_ms=CASE WHEN retry_ms>? THEN NULL ELSE coalesce(queued_ms,?) END
        WHERE account_id=? AND chat_id=?""",
        (reason, now, now, now, *key),
    )


class Dispatch:
    """One persisted slot per account/chat; at most six queue heads compared per turn."""

    def __init__(self, db):
        self.db = db
        self.managed = set()
        self.reset()

    def reset(self):
        self.next_roster = self.next_tick = self.next_prune = 0
        self.recover = True
        self.active = {}
        self.spread = set()
        self.streak = 0
        if has(self.db, "social_polls"):
            with self.db:
                ensure(self.db)
                self.db.execute("UPDATE social_polls SET checked_ms=NULL WHERE checked_ms IS NOT NULL")
                self.managed = set(
                    map(tuple, self.db.execute("SELECT account_id,chat_id FROM social_polls"))
                )

    def invalidate_all(self):
        if has(self.db, "social_polls"):
            with self.db:
                self.db.execute("UPDATE social_polls SET checked_ms=NULL WHERE checked_ms IS NOT NULL")

    def roster(self, now):
        db = self.db
        current = targets(db)
        prior = {
            (a, c): p
            for a, c, p in db.execute("SELECT account_id,chat_id,person_id FROM social_schedule")
        }
        removed = self.managed - current.keys()
        with db:
            db.executemany("DELETE FROM social_polls WHERE account_id=? AND chat_id=?", removed)
            for key, person in current.items():
                if prior.get(key) == person:
                    continue
                db.execute("INSERT OR IGNORE INTO social_polls(account_id,chat_id) VALUES(?,?)", key)
                p, reason, age = idle(db, key, now)
                db.execute(
                    """INSERT OR REPLACE INTO social_schedule(account_id,chat_id,person_id,
                    priority,reason,next_poll_ms,age_ms) VALUES(?,?,?,?,?,?,?)""",
                    (*key, person, p, reason, now, age),
                )
                db.execute(
                    "UPDATE social_polls SET checked_ms=NULL WHERE account_id=? AND chat_id=?", key
                )
                self.active.pop(key, None)
            if self.recover:
                self.spread = set(current) if len(current) >= 100 else set()
                # Keep an earlier queue age and unconsumed WS hints. Recover using normal lanes.
                db.execute(
                    """UPDATE social_schedule SET started_ms=NULL,
                    queued_ms=CASE WHEN retry_ms>? THEN NULL ELSE coalesce(queued_ms,?) END,
                    next_poll_ms=max(coalesce(retry_ms,0),min(next_poll_ms,?))""",
                    (now, now, now),
                )
        self.managed = set(current)
        self.recover = False
        self.next_roster = now + 30_000

    def wake(self, key, now, reason):
        """Caller holds the writer transaction. Retry backoff still wins over a new hint."""
        enqueue(self.db, key, now, reason)

    def policy(self, key, now):
        task = self.active.get(key)
        if task and task.priority <= 2:
            p, reason, age = task.priority, task.reason, None
        else:
            p, reason, age = idle(self.db, key, now)
            if task:
                reason = task.reason
        return p, reason, age, task.deadline if task else None

    def reclassify(self, key, now):
        p, reason, age, due = self.policy(key, now)
        self.db.execute(
            """UPDATE social_schedule SET priority=?,reason=?,age_ms=?,deadline_ms=?,
            next_poll_ms=CASE WHEN queued_ms IS NOT NULL OR retry_ms IS NOT NULL OR urgent IS NOT NULL
                THEN next_poll_ms ELSE coalesce((SELECT max(?,attempt_ms+?) FROM social_polls
                WHERE account_id=? AND chat_id=?),next_poll_ms) END
            WHERE account_id=? AND chat_id=?""",
            (p, reason, age, due, now, INTERVALS[p] * 1000, *key, *key),
        )

    def tick(self, now):
        if now < self.next_tick:
            return
        db = self.db
        if now >= self.next_roster:
            self.roster(now)
        prior = self.active
        self.active = signals(db, now)
        changed = {
            k
            for k in self.active.keys() | prior.keys()
            if self.active.get(k) != prior.get(k) and k in self.managed
        }
        changed.update(
            map(
                tuple,
                db.execute("SELECT account_id,chat_id FROM social_schedule WHERE age_ms<=?", (now,)),
            )
        )
        with db:
            for key in changed:
                self.reclassify(key, now)
            for key, signal in self.active.items():
                if signal.barrier is not None and key in self.managed:
                    attempt = db.execute(
                        "SELECT attempt_ms FROM social_polls WHERE account_id=? AND chat_id=?", key
                    ).fetchone()[0]
                    if (attempt or 0) < signal.barrier:
                        self.wake(key, now, "到期或执行前复核")
            if db.execute(
                """SELECT 1 FROM social_schedule WHERE queued_ms IS NULL
               AND next_poll_ms<=? LIMIT 1""",
                (now,),
            ).fetchone():
                db.execute(
                    """UPDATE social_schedule SET queued_ms=next_poll_ms,retry_ms=NULL
                    WHERE queued_ms IS NULL AND next_poll_ms<=?""",
                    (now,),
                )
            if now >= self.next_prune:
                db.execute("DELETE FROM social_check_log WHERE at_ms<?", (now - DAY,))
                self.next_prune = now + 5 * MINUTE
        self.next_tick = now + 1000

    def pick(self, now):
        heads = []
        for p, limit in enumerate(WAITS):
            row = self.db.execute(
                """SELECT account_id,chat_id,queued_ms FROM social_schedule
                WHERE lane=? AND queued_ms IS NOT NULL ORDER BY queued_ms LIMIT 1""",
                (p,),
            ).fetchone()
            if row:
                heads.append((p, row[2] + limit * 1000, tuple(row[:2])))
        if not heads:
            self.streak = 0
            return None
        # Serve overdue work by target time. Reserve one slot after 15 urgent reads,
        # even under a sustained stream of new WS events.
        lane, _, key = heads[0]
        if lane == 0 and (self.streak < 15 or len(heads) == 1):
            self.streak += 1
        else:
            self.streak = 0
            contenders = heads[1:] if lane == 0 else heads
            _, _, key = min(contenders, key=lambda h: (h[1] > now, h[1] if h[1] <= now else h[0]))
        return key

    def begin(self, key, now):
        self.db.execute(
            """UPDATE social_schedule SET started_ms=?,interrupted=0,
            last_wait_ms=max(0,?-coalesce(queued_ms,?)) WHERE account_id=? AND chat_id=?""",
            (now, now, now, *key),
        )
        self.started = time.monotonic()

    def end(self, key, now, result, retry=None):
        db = self.db
        duration = round((time.monotonic() - self.started) * 1000)
        p, reason, age, due = self.policy(key, now)
        period = INTERVALS[p]
        # Once after a large reconnect, phase in the next idle checks over the
        # latter half of the period. All subsequent ordinary intervals stay fixed.
        if key in self.spread and result == "ok":
            self.spread.discard(key)
            if p >= 3:
                period -= crc32(repr(key).encode()) % (period // 2)
        from . import social_buffer

        # The durable transport resumes only unresolved hints, never idle chats.
        when = (
            retry if retry is not None else (2**62 if social_buffer.enabled(db) else now + period * 1000)
        )
        with db:
            db.execute(
                """INSERT INTO social_check_log(account_id,chat_id,person_id,priority,reason,
                at_ms,wait_ms,duration_ms,result) SELECT account_id,chat_id,person_id,lane,
                coalesce(urgent,reason),started_ms,last_wait_ms,?,? FROM social_schedule
                WHERE account_id=? AND chat_id=?""",
                (duration, result, *key),
            )
            db.execute(
                """UPDATE social_schedule SET priority=?,reason=?,age_ms=?,deadline_ms=?,
                next_poll_ms=CASE WHEN interrupted THEN coalesce(?,?) ELSE ? END,
                urgent=CASE WHEN interrupted THEN '目录变更复查' END,
                queued_ms=CASE WHEN interrupted AND ? IS NULL THEN ? END,
                started_ms=NULL,retry_ms=?
                WHERE account_id=? AND chat_id=?""",
                (p, reason, age, due, retry, now, when, retry, now, retry, *key),
            )


def backlog(db, now):
    queued = overdue = 0
    for p, n, late in db.execute(
        f"""SELECT lane,count(*),sum(queued_ms<=? - {WAIT_SQL})
      FROM social_schedule WHERE queued_ms IS NOT NULL AND started_ms IS NULL GROUP BY lane""",
        (now,),
    ):
        queued += n
        overdue += late
    return queued, overdue


def summary(db, person_id, private, now, stats):
    """No raw scope, identity, message or Apple receipt is exported via MCP."""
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
        "enabled": False,
        "online": stats["online"],
        "now_ms": now,
        "tracked": 0,
        "fresh": stats["verified"],
        "queued": 0,
        "overdue": 0,
        "checks_hour": 0,
        "errors_hour": 0,
        "avg_wait_ms": 0,
        "max_wait_ms": 0,
        "avg_duration_ms": 0,
        "checks_saved_pct": None,
        "queues": queues,
    }
    if private:
        result.update(rows=[], recent=[])
    if person_id is not None:
        result["personal"] = None
    if not has(db, "social_schedule"):
        return result
    result["enabled"] = True
    rate = 0
    for p, priority, count, queued, overdue, first in db.execute(
        f"""SELECT lane,priority,count(*),
            count(queued_ms) FILTER (WHERE started_ms IS NULL),
            sum(CASE WHEN queued_ms IS NOT NULL AND started_ms IS NULL AND queued_ms<=? - {WAIT_SQL} THEN 1 ELSE 0 END),
            min(queued_ms) FILTER (WHERE started_ms IS NULL)
            FROM social_schedule GROUP BY lane,priority""",
        (now,),
    ):
        q = queues[p]
        for k, v in (("tracked", count), ("queued", queued), ("overdue", overdue)):
            q[k] += v
            result[k] += v
        q["oldest_wait_ms"] = max(q["oldest_wait_ms"], now - (first or now))
        rate += count / INTERVALS[priority]
    if result["tracked"]:
        result["checks_saved_pct"] = round(100 * (1 - rate * 30 / result["tracked"]), 1)
    total_wait = total_time = 0
    for priority, count, errors, wait, longest, duration in db.execute(
        """SELECT priority,count(*),
            sum(result IN ('retry','offline')),sum(wait_ms),max(wait_ms),sum(duration_ms)
            FROM social_check_log WHERE at_ms BETWEEN ? AND ? GROUP BY priority""",
        (now - 3600000, now),
    ):
        queues[priority]["checks_hour"] = count
        result["checks_hour"] += count
        result["errors_hour"] += errors
        result["max_wait_ms"] = max(result["max_wait_ms"], longest)
        total_wait += wait
        total_time += duration
    result["avg_wait_ms"] = round(total_wait / max(1, result["checks_hour"]))
    result["avg_duration_ms"] = round(total_time / max(1, result["checks_hour"]))
    if private or person_id is not None:
        sql = """SELECT alias,s.person_id,lane,coalesce(urgent,reason),checked_ms,next_poll_ms,
            deadline_ms,queued_ms,last_wait_ms,started_ms,retry_ms FROM social_schedule s
            JOIN social_polls USING(account_id,chat_id) JOIN people USING(person_id)"""
        params = ()
        if person_id is not None:
            sql += " WHERE s.person_id=?"
            params = (person_id,)
        for alias, person, p, reason, last, due, deadline, queued, wait, start, retry in db.execute(
            sql + " ORDER BY lane,next_poll_ms,alias", params
        ):
            elapsed = max(0, (start or now) - (queued or now))
            status = "checking" if start else "queued" if queued else "backoff" if retry else "scheduled"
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
                "status": status,
                "overdue": status == "queued" and elapsed >= WAITS[p] * 1000,
            }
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
                "result": status,
            }
            for name, p, reason, ts, wait, duration, status in db.execute(
                """SELECT alias,priority,reason,at_ms,social_check_log.wait_ms,duration_ms,result FROM social_check_log
            JOIN people USING(person_id) ORDER BY id DESC LIMIT 40"""
            )
        ]
    return result
