"""The queue consumes local, already resolved archive rows. No live services involved."""

import sqlite3
from contextlib import closing

import pytest
from test_wechat_listener import KEY, START

from beeper_personal import social_buffer, social_grants, social_lifecycle, social_poll
from beeper_personal import social_scheduler as queue

pytest_plugins = ("test_wechat_listener",)
BASE = START * 1000


@pytest.fixture
def fixture(ctx):
    archive, _, _, _, person = ctx
    db = archive.db
    with db:
        social_lifecycle.enable(db, BASE)
        social_buffer.install(db, BASE)
    return db, person


def receive(db, mid, ts=BASE + 1, *, owner=False, now=None, sender="friend"):
    with db:
        row = db.execute(
            """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)
            VALUES('a','chat',?,?,'2031-01-02T10:00:00+08:00',?,?,'TEXT','sample') RETURNING *""",
            (mid, ts, "self" if owner else sender, int(owner)),
        ).fetchone()
        social_lifecycle.capture(db, row, now or ts)
    return row["msg_pk"]


def states(db):
    return dict(db.execute("SELECT msg_pk,state FROM social_inputs"))


def relabel(db, person, tag):
    with db:
        db.execute("DELETE FROM person_tags WHERE person_id=?", (person,))
        db.execute("INSERT INTO person_tags VALUES(?,?,?)", (person, tag, 0))


def test_per_message_dedup_coalesces_wakes_only_and_keeps_late_arrivals(fixture):
    db, person = fixture
    assert queue.tick(db, BASE) == 0
    assert not states(db)  # The pre-upgrade archive is not replayed.
    a = receive(db, "a", BASE + 2)
    b = receive(db, "b", BASE + 2, owner=True)
    with db:
        queue.wake(db, *KEY, BASE + 4)
        social_lifecycle.capture(
            db, db.execute("SELECT * FROM messages WHERE msg_pk=?", (b,)).fetchone(), BASE + 5
        )
    assert states(db) == {a: "buffered", b: "buffered"}
    assert queue.backlog(db, BASE + 1002) == (1, 1)
    assert queue.tick(db, BASE + 1002) == 1
    assert states(db) == {a: "queued", b: "queued"}
    assert queue.tick(db, BASE + 1003) == 0
    with db:
        for pk in (a, b):
            db.execute("INSERT INTO social_audits VALUES(?,'live',?,'{}')", (pk, BASE + 1200))
            social_buffer.analyzed(db, person, BASE + 2, pk, BASE + 1200)
        db.execute("UPDATE social_inputs SET state='buffered'")  # Emulate a producer retry.
    # One late frame and one at the same timestamp as a previous claim.
    c = receive(db, "late", BASE + 1, now=BASE + 1201)
    d = receive(db, "same", BASE + 2, now=BASE + 1202)
    assert queue.tick(db, BASE + 1203) == 1
    assert states(db) == {a: "done", b: "done", c: "queued", d: "queued"}
    info = queue.summary(db, person, False, BASE + 1203, {})
    assert info["checks_hour"] == 2 and info["analysis_queued_hour"] == 4
    assert "rows" not in info and "recent" not in info
    user = info["personal"]
    assert user["latest_message_ms"] == user["last_analyzed_message_ms"] == BASE + 2
    assert user["last_analyzed_ms"] == BASE + 1200
    assert user["last_checked_ms"] == BASE + 1203 and user["analysis_state"] == "queued"
    assert not {"person_id", "alias", "latest_pk", "analyzed_pk"} & user.keys()


@pytest.mark.parametrize(
    "tag,expected",
    [
        ("partner", "queued"),
        ("family", "queued"),
        ("close_friend", "queued"),
        ("classmate", "local"),
        ("friend", "local"),
        ("stranger", None),
        ("merchant", None),
    ],
)
def test_only_close_policy_can_queue_inference(fixture, tag, expected):
    db, person = fixture
    relabel(db, person, tag)
    pk = receive(db, "n")
    assert queue.tick(db, BASE + 5) == int(expected is not None)
    assert states(db).get(pk) == expected
    data = queue.summary(db, person, True, BASE + 5, {})
    assert data["analysis_queued_hour"] == int(expected == "queued")
    assert data["tracked"] == int(expected is not None)
    if expected:
        assert data["rows"][0]["person_id"] == person
        assert data["rows"][0]["priority"] == ("P0" if expected == "queued" else "P2")
    else:
        assert not data["rows"] and not data["personal"]
        assert not queue.wake(db, *KEY, BASE + 6)
    assert not db.execute("SELECT 1 FROM social_apple_jobs").fetchone()


def test_both_frozen_and_current_policy_must_allow_inference(fixture):
    db, person = fixture
    pk = receive(db, "close")
    relabel(db, person, "classmate")
    queue.tick(db, BASE + 2)
    assert states(db)[pk] == "local"
    other = receive(db, "ordinary", BASE + 3)
    with db:
        db.execute("UPDATE social_inputs SET state='buffered' WHERE msg_pk=?", (other,))
    relabel(db, person, "family")
    queue.tick(db, BASE + 4)
    assert states(db)[other] == "local"
    muted = receive(db, "muted", BASE + 5)
    relabel(db, person, "merchant")
    queue.tick(db, BASE + 6)
    assert states(db)[muted] == "ignored"
    relabel(db, person, "partner")
    queue.tick(db, BASE + 7)
    assert states(db)[muted] == "ignored"
    assert queue.summary(db, None, False, BASE + 7, {})["analysis_queued_hour"] == 0


def test_deleted_and_ambiguous_chat_cannot_trigger_model(fixture):
    db, _ = fixture
    a = receive(db, "withdrawn")
    with db:
        db.execute("UPDATE messages SET deleted=1 WHERE msg_pk=?", (a,))
    queue.tick(db, BASE + 2)
    assert states(db)[a] == "withdrawn"
    b = receive(db, "before_ambiguity", BASE + 3)
    receive(db, "unknown", BASE + 4, sender="different_sender")
    queue.tick(db, BASE + 5)
    assert states(db)[b] == "ignored"
    assert not db.execute("SELECT 1 FROM social_db_schedule").fetchone()


def test_durable_wake_atomic_rollback_and_no_network_freshness(fixture):
    db, person = fixture
    with db:
        db.execute(
            """INSERT OR REPLACE INTO social_polls(account_id,chat_id,checked_ms)
            VALUES('a','chat',?)""",
            (BASE - 100000,),
        )
        db.execute("""CREATE TEMP TRIGGER fail_log BEFORE INSERT ON social_db_checks
            BEGIN SELECT raise(ABORT,'fixture disk error'); END""")
    a = receive(db, "buffer")
    with pytest.raises(sqlite3.IntegrityError, match="fixture disk error"):
        queue.tick(db, BASE + 3)
    assert states(db)[a] == "buffered" and queue.backlog(db, BASE + 3) == (1, 0)
    assert not db.execute("SELECT 1 FROM social_db_checks").fetchone()
    path = db.execute("PRAGMA database_list").fetchone()[2]
    # Independent reader process resumes committed work; no in-memory cursor is needed.
    with closing(sqlite3.connect(path)) as other:
        with other:
            queue.ensure(other, BASE + 4000)
        assert queue.tick(other, BASE + 5000) == 1
    assert states(db)[a] == "queued"
    assert db.execute("SELECT checked_ms FROM social_polls").fetchone()[0] == BASE - 100000
    info = social_poll.scheduler(db, person, private=True, now_ms=BASE + 5000)
    status = social_poll.stats(db, BASE + 5000)
    assert status["last_checked_ms"] == BASE + 5000
    assert status["last_verified_ms"] == BASE - 100000 and status["verified"] == 0
    assert info["personal"]["last_wait_ms"] == 4999
    assert info["recent"][0]["analysis_queued"] == 1


def test_p4_stays_asleep_until_new_message_or_specific_deadline(fixture):
    db, person = fixture
    relabel(db, person, "friend")
    a = receive(db, "one")
    queue.tick(db, BASE + 2)

    def lane(now):
        return queue.summary(db, person, False, now, {})["personal"]

    assert lane(BASE + 2)["next_poll_ms"] == BASE + 2 + 1800000
    queue.tick(db, BASE + 2 + 1800000)
    assert lane(BASE + 2 + 1800000)["priority"] == "P3"
    now = BASE + 8 * queue.DAY
    queue.tick(db, now)
    assert lane(now)["status"] == "sleeping" and lane(now)["next_poll_ms"] is None
    assert queue.tick(db, now + queue.DAY) == 0
    now += queue.DAY
    due = now + 3600000
    with db:
        db.execute(
            """INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,
            kind,phase,origin,last_ts,revision,updated_ms,due_ms)
            SELECT person_id,account_id,chat_id,bound_ms,'game','accepted',msg_pk,ts,1,?,?
            FROM social_inputs WHERE msg_pk=?""",
            (now, due, a),
        )
    queue.tick(db, now)
    assert lane(now)["priority"] == "P4" and lane(now)["deadline_ms"] == due
    assert queue.tick(db, due - 60001) == 0
    assert queue.tick(db, due - 60000) == 1
    assert lane(due - 60000)["priority"] == "P0"
    assert queue.tick(db, due) == 1
    assert queue.tick(db, due + 60000) == 1
    assert lane(due + 60000)["priority"] == "P4"
    receive(db, "new", due + 60001)
    assert lane(due + 60001)["priority"] == "P0"
    assert queue.tick(db, due + 60001) == 1
    assert lane(due + 60001)["priority"] == "P2"


def test_incomplete_ingress_blocks_remote_freshness_without_blocking_local_checks(fixture):
    db, _ = fixture
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('ws','online'),('heartbeat',?)", (str(START),))
        db.execute(
            "INSERT OR REPLACE INTO social_polls(account_id,chat_id,checked_ms) VALUES('a','chat',?)",
            (BASE,),
        )
    assert social_poll.stats(db, BASE)["verified"] == 1
    with db:
        db.execute(
            "INSERT INTO social_ingress VALUES('a','chat','unknown',?,'message.upserted',?)",
            (BASE, BASE + 5000),
        )
        queue.wake(db, *KEY, BASE)
    assert queue.tick(db, BASE + 100) == 1
    info = social_poll.scheduler(db, now_ms=BASE + 100)
    assert info["checks_hour"] == 1 and info["fresh"] == 0
    assert not social_poll.fresh(db, *KEY, BASE, BASE + 100)


def enable_roles(db, person, tag):
    relabel(db, person, tag)
    with db:
        social_buffer.install_roles(db, BASE)


def approve(db, person, capabilities, *, when=BASE, expires=BASE + queue.DAY):
    with db:
        proposal = social_grants.preview(
            db,
            {
                "person_id": person,
                "account_id": KEY[0],
                "chat_id": KEY[1],
                "capabilities": capabilities,
                "execution": "simulation",
                "expires_ms": expires,
            },
            when,
        )
        return social_grants.approve(db, proposal["token"], when)["id"]


@pytest.mark.parametrize(
    ("tag", "role"),
    [
        ("partner", "family"),
        ("family", "family"),
        ("close_friend", "important"),
        ("classmate", "review"),
        ("friend", "review"),
        ("leader", "leader"),
    ],
)
def test_role_opt_in_closes_idle_checks_without_dropping_arrivals(fixture, tag, role):
    db, person = fixture
    with db:
        # Simulate an overdue, ordinary periodic check left by the previous release.
        db.execute("UPDATE social_db_schedule SET queued_ms=?", (BASE - 100,))
    enable_roles(db, person, tag)
    assert queue.tick(db, BASE) == 0
    assert queue.backlog(db, BASE) == (0, 0)
    pk = receive(db, "hello")
    assert queue.tick(db, BASE + 1) == 1
    assert states(db)[pk] == "local"
    info = queue.summary(db, person, True, BASE + 1, {})
    assert info["analysis_queued_hour"] == 0 and info["checks_hour"] == 1
    for row in (info["personal"], info["rows"][0]):
        assert row["mode"] == role and row["priority"] == "P4" and row["next_poll_ms"] is None
        if role == "leader":
            assert row["leader_allowed"] is False
    # Even a prior open event must not revive idle periodic checks in these roles.
    with db:
        db.execute(
            """INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,
            kind,phase,origin,last_ts,revision,updated_ms)
            SELECT person_id,account_id,chat_id,bound_ms,'game','requested',msg_pk,ts,1,ts
            FROM social_inputs WHERE msg_pk=?""",
            (pk,),
        )
    for delay in (2, 30000, 300000, 1800000, 3600000, queue.DAY):
        assert queue.tick(db, BASE + delay) == 0
    assert db.execute("SELECT count(*) FROM social_db_checks").fetchone()[0] == 1


def test_leader_requires_explicit_current_approval_and_frozen_permission(fixture):
    db, person = fixture
    enable_roles(db, person, "leader")
    previous = receive(db, "pre-approval")
    assert queue.tick(db, BASE + 1) == 1
    grant = approve(db, person, ["leader.create"], when=BASE + 2)
    assert queue.tick(db, BASE + 2) == 0
    info = queue.summary(db, person, True, BASE + 2, {})
    assert info["personal"]["leader_allowed"] is True and info["rows"][0]["priority"] == "P2"
    fresh = receive(db, "permitted", BASE + 3)
    assert queue.tick(db, BASE + 3) == 1
    assert states(db) == {previous: "local", fresh: "queued"}
    assert queue.summary(db, person, False, BASE + 3, {})["analysis_queued_hour"] == 1
    with db:
        db.execute("UPDATE social_inputs SET state='done' WHERE msg_pk=?", (fresh,))
    queue.tick(db, BASE + 4)
    assert queue.summary(db, person, False, BASE + 4, {})["personal"]["priority"] == "P2"
    waiting = receive(db, "pending", BASE + 5)
    with db:
        social_grants.revoke(db, grant, BASE + 6)
    assert queue.tick(db, BASE + 6) == 1
    assert states(db)[waiting] == "local"
    status = queue.summary(db, person, False, BASE + 6, {})
    assert status["personal"]["priority"] == "P4" and not status["personal"]["leader_allowed"]
    assert status["analysis_queued_hour"] == 1
    assert queue.tick(db, BASE + 1800100) == 0


def test_leader_expiry_or_tag_change_prevents_buffered_analysis(fixture):
    db, person = fixture
    enable_roles(db, person, "leader")
    approve(db, person, ["leader.create"], expires=BASE + 1000)
    pending = receive(db, "early")
    assert queue.tick(db, BASE + 1001) == 1
    assert states(db)[pending] == "local"
    approve(db, person, ["leader.create"], when=BASE + 1002)
    next_pk = receive(db, "later", BASE + 1003)
    relabel(db, person, "close_friend")
    queue.tick(db, BASE + 1004)
    assert states(db)[next_pk] == "local"
    row = queue.summary(db, person, False, BASE + 1004, {})["personal"]
    assert row["priority"] == "P4" and row["mode"] == "important"


def test_reply_timer_and_pending_completion_override_role_sleep(fixture):
    db, person = fixture
    enable_roles(db, person, "classmate")
    approve(db, person, ["reply.create", "reply.complete"])
    receive(db, "new")
    queue.tick(db, BASE + 1)
    social_lifecycle.reconcile(db, BASE + 1)
    queue.tick(db, BASE + 2)
    row = queue.summary(db, person, False, BASE + 2, {})["personal"]
    due = BASE + 300001
    assert row["priority"] == "P0" and row["deadline_ms"] == due

    def check(now):
        with db:
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('ws','online'),('heartbeat',?)", (str(now // 1000),)
            )
            db.execute(
                "INSERT OR REPLACE INTO social_polls(account_id,chat_id,checked_ms) VALUES('a','chat',?)",
                (now,),
            )
        social_lifecycle.reconcile(db, now)
        queue.tick(db, now)
        return queue.summary(db, person, False, now, {})["personal"]

    opened = check(due)
    assert opened["priority"] == "P0" and opened["reason"] == "待勾选回复提醒"
    receive(db, "reply", due + 1000, owner=True)
    finished = check(due + 1000)
    assert finished["priority"] == "P4" and finished["next_poll_ms"] is None
    assert dict(db.execute("SELECT capability,state FROM social_effects")) == {
        "reply.create": "simulated",
        "reply.complete": "simulated",
    }
    assert not db.execute("SELECT 1 FROM social_apple_jobs").fetchone()
