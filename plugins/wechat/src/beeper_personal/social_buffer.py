"""Local intake policy. Messages stay in the archive. Queues store references only."""

from .followup_rules import MINUTE

CLOSE = frozenset({"family", "partner", "close_friend"})


def enabled(db):
    return bool(db.execute("SELECT 1 FROM meta WHERE key='social_db_since'").fetchone())


def resolve(tags):
    if "merchant" in tags:
        return "filter"
    if "stranger" in tags or not tags.intersection(CLOSE | {"classmate", "friend"}):
        return "archive"
    return "close" if tags.intersection(CLOSE) else "review"


def mode(db, person_id):
    return resolve(
        {t[0] for t in db.execute("SELECT tag_id FROM person_tags WHERE person_id=?", (person_id,))}
    )


def wait_minutes(db, person_id):
    return 5 if enabled(db) and mode(db, person_id) in ("close", "review") else None


def ensure(db, now):
    """Enable once in the owner's migration transaction, without replaying the archive."""
    db.execute("""CREATE TABLE IF NOT EXISTS social_progress(
      person_id TEXT PRIMARY KEY REFERENCES people ON DELETE CASCADE,
      latest_message_ms INTEGER,last_analyzed_ms INTEGER,last_analyzed_message_ms INTEGER,
      latest_pk INTEGER,analyzed_pk INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_ingress(
        account_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
        changed_ms INTEGER NOT NULL,kind TEXT NOT NULL, next_ms INTEGER NOT NULL,
        PRIMARY KEY(account_id,chat_id,message_id)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS social_ingress_due ON social_ingress(next_ms)")
    db.execute("""CREATE TABLE IF NOT EXISTS social_local_policy(
        msg_pk INTEGER PRIMARY KEY REFERENCES social_inputs ON DELETE CASCADE,
        mode TEXT NOT NULL CHECK(mode IN ('close','review')),received_ms INTEGER NOT NULL)""")
    if enabled(db):
        return
    db.execute("INSERT INTO meta VALUES('social_db_since',?)", (str(now),))
    # Initial watermarks describe the existing archive. They never enqueue old messages.
    from .legacy_scheduler import targets

    for key, person in targets(db).items():
        row = db.execute(
            """SELECT ts,msg_pk FROM messages WHERE account_id=? AND chat_id=?
            AND deleted=0 AND is_sender IS NOT NULL AND kind NOT IN ('NOTICE','REACTION')
            ORDER BY ts DESC,id DESC LIMIT 1""",
            key,
        ).fetchone()
        if row:
            note(db, person, *row)
    for person, ts, pk, when in db.execute("""SELECT i.person_id,i.ts,i.msg_pk,a.recorded_ms
            FROM social_inputs i JOIN social_audits a ON a.msg_pk=i.msg_pk AND a.mode='live'
            WHERE i.valid=1 AND json_extract(a.data,'$.fact_engine')='model'
            ORDER BY a.recorded_ms"""):
        if mode(db, person) not in ("archive", "filter"):
            analyzed(db, person, ts, pk, when)
    # No notification is replayed just because the owner's rules changed.
    db.execute("""UPDATE social_schedule SET urgent=NULL,queued_ms=NULL,started_ms=NULL,
         retry_ms=NULL WHERE NOT EXISTS(SELECT 1 FROM social_poll_pending h
         WHERE h.account_id=social_schedule.account_id AND h.chat_id=social_schedule.chat_id)""")
    db.execute("UPDATE social_polls SET checked_ms=NULL")
    db.execute(
        """INSERT OR IGNORE INTO social_ingress
       SELECT account_id,chat_id,message_id,?,'message.upserted',? FROM social_poll_pending""",
        (now, now),
    )
    db.execute("UPDATE social_schedule SET next_poll_ms=?", (2**62,))


def install(db, now):
    from . import social_digest, social_scheduler

    ensure(db, now)
    social_scheduler.ensure(db, now)
    social_digest.ensure(db)


def can_analyze(db, pk):
    who = db.execute(
        """SELECT person_id FROM social_inputs JOIN social_local_policy USING(msg_pk)
       WHERE msg_pk=? AND mode='close' AND valid=1""",
        (pk,),
    ).fetchone()
    return bool(who and mode(db, who[0]) == "close")


def note(db, person, ts, pk):
    db.execute(
        """INSERT INTO social_progress(person_id,latest_message_ms,latest_pk)
        VALUES(?,?,?) ON CONFLICT(person_id) DO UPDATE SET
          latest_message_ms=excluded.latest_message_ms,latest_pk=excluded.latest_pk
        WHERE latest_message_ms IS NULL OR (latest_message_ms,latest_pk)<(excluded.latest_message_ms,excluded.latest_pk)""",
        (person, ts, pk),
    )


def analyzed(db, person, ts, pk, now):
    db.execute(
        """INSERT INTO social_progress(person_id,last_analyzed_ms,last_analyzed_message_ms,analyzed_pk)
      VALUES(?,?,?,?) ON CONFLICT(person_id) DO UPDATE SET
      last_analyzed_ms=max(coalesce(last_analyzed_ms,0),excluded.last_analyzed_ms),
      last_analyzed_message_ms=max(coalesce(last_analyzed_message_ms,0),excluded.last_analyzed_message_ms),
      analyzed_pk=CASE WHEN last_analyzed_message_ms IS NULL OR
       (last_analyzed_message_ms,analyzed_pk)<(excluded.last_analyzed_message_ms,excluded.analyzed_pk)
       THEN excluded.analyzed_pk ELSE analyzed_pk END""",
        (person, now, ts, pk),
    )


def progress(db, person_id):
    fields = (
        "latest_message_ms",
        "last_analyzed_ms",
        "last_analyzed_message_ms",
        "latest_pk",
        "analyzed_pk",
    )
    policy = mode(db, person_id)
    row = None
    if enabled(db) and policy != "filter":
        row = db.execute(
            "SELECT " + ",".join(fields) + " FROM social_progress WHERE person_id=?", (person_id,)
        ).fetchone()
    info = {"mode": policy, **dict(zip(fields, row or [None] * len(fields), strict=True))}
    state = {"filter": "filtered", "archive": "archive"}.get(policy, "empty")
    if row and policy in ("close", "review"):
        latest = db.execute(
            "SELECT state,engine FROM social_inputs WHERE msg_pk=? AND person_id=?",
            (info["latest_pk"], person_id),
        ).fetchone()
        if latest:
            state = latest[0]
            if state == "done":
                state = "fallback" if latest[1] == "fallback" else "decided"
    info["analysis_state"] = state
    return info


def record(db, row, policy, now):
    from . import social_scheduler

    db.execute("INSERT INTO social_local_policy VALUES(?,?,?)", (row["msg_pk"], policy, now))
    note(db, row["person_id"], row["ts"], row["msg_pk"])
    social_scheduler.wake(db, row["account_id"], row["chat_id"], now)


def record_local_audit(db, r, now):
    from . import social_audit, social_context, social_plan

    if (
        not r["valid"]
        or db.execute(
            "SELECT 1 FROM social_audits WHERE mode='live' AND msg_pk=?", (r["msg_pk"],)
        ).fetchone()
    ):
        return
    m = db.execute("SELECT kind,text FROM messages WHERE msg_pk=?", (r["msg_pk"],)).fetchone()
    payload = {
        "messages": [
            {
                "msg_pk": r["msg_pk"],
                "ts": r["ts"],
                "direction": r["direction"],
                "kind": "TEXT" if m[0] == "TEXT" else "MEDIA",
                "text": social_context._body(m[0], m[1]),
            }
        ],
        "open_events": [],
    }
    plan = social_plan.fallback(payload, [])
    plan.update(topic="本地查看提醒", summary="普通联系人只按未回复轮次计时，未调用 AI。")
    social_audit.record(db, r, payload, [], plan, "local", now)


def last_inbound(db, first, now):
    """One sliding window. Timestamp is the quiet period anchor, not the execution time."""
    return db.execute(
        """SELECT * FROM social_inputs WHERE person_id=? AND account_id=? AND chat_id=?
         AND bound_ms=? AND direction='peer' AND valid=1 AND ts BETWEEN ? AND ?
         ORDER BY ts DESC,msg_pk DESC LIMIT 1""",
        (first["person_id"], first["account_id"], first["chat_id"], first["bound_ms"], first["ts"], now),
    ).fetchone()


def open_reply(db, person_id, now=None):
    """Return an unresolved digest reply reservation only, never an event or task.

    Fold a person's multiple bound chats together for deduplication. An owner
    response in the original chat, withdrawal or unbinding ends the reservation.
    Reading this function never writes, schedules work or calls the Apple bridge.
    """
    if not db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='social_digest_feedback'"
    ).fetchone():
        return None
    end = 2**63 - 1 if now is None else now
    found = db.execute(
        """SELECT f.status,f.due_ms FROM social_digest_feedback f
            JOIN social_inputs i ON i.msg_pk=f.source JOIN social_digest_reports d USING(day)
            JOIN messages m ON m.msg_pk=i.msg_pk
            JOIN identities x ON x.account_id=i.account_id AND x.sender_id=m.sender_id
                AND x.person_id=i.person_id AND x.enabled_since_ms=i.bound_ms
            JOIN chats c ON c.account_id=i.account_id AND c.id=i.chat_id
            WHERE i.person_id=? AND f.issued_ms<=? AND i.valid=1 AND i.direction='peer'
              AND c.active=1 AND c.kind='single' AND m.deleted=0 AND m.edited_at IS NULL
              AND f.status IN ('requested','reminded','review')
              AND json_extract(d.payload,'$.items['||(f.number-1)||'].kind')='reply'
              AND NOT EXISTS (SELECT 1 FROM social_inputs a WHERE a.person_id=i.person_id
                  AND a.account_id=i.account_id AND a.chat_id=i.chat_id AND a.bound_ms=i.bound_ms
                  AND a.valid=1 AND a.direction='owner' AND (a.ts,a.msg_pk)>(i.ts,i.msg_pk) AND a.ts<=?)
            ORDER BY i.ts DESC LIMIT 1""",
        (person_id, end, end),
    ).fetchone()
    return {"status": found[0], "due_ms": found[1]} if found else None


def has_unfinished(db, person_id, except_window):
    if open_reply(db, person_id):
        return True
    return bool(
        db.execute(
            """SELECT 1 FROM social_effects e WHERE e.person_id=? AND e.capability='reply.create'
        AND e.window_id!=? AND (e.state IN ('apple_pending','apple_sent','created','unknown') OR EXISTS(
           SELECT 1 FROM social_apple_jobs j WHERE j.effect_id=e.id AND j.receipt IN ('dispatched','created','unknown')))
        AND NOT EXISTS(SELECT 1 FROM social_effects d WHERE d.original_id=e.id
          AND d.capability='reply.complete' AND d.state='completed') LIMIT 1""",
            (person_id, except_window),
        ).fetchone()
    )


def gated_due(db, first, now):
    last = last_inbound(db, first, now)
    return (last or first)["ts"] + 5 * MINUTE
