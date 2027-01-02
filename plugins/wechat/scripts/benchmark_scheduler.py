"""Offline SQLite queue benchmark. From the plugin directory run

PYTHONPATH=src .venv/bin/python scripts/benchmark_scheduler.py

Each simulated second allows one bounded local tick. No WebSocket, Beeper API,
AI, notification, device, stored credentials or production database are used.
Role mode exercises recently active but passive family, friends and classmates,
plus synthetic leader approvals. Use --legacy to repeat the previous profile.
"""

import argparse
import json
import time
from contextlib import closing
from datetime import datetime

from beeper_personal import social_buffer, social_grants, social_lifecycle
from beeper_personal import social_scheduler as queues
from beeper_personal.archive import Archive

START = datetime.fromisoformat("2031-01-02T10:00:00+08:00")
BASE = int(START.timestamp()) * 1000
MIX = (3, 7, 20, 170, 300)


def seed(db, size, *, roles=True):
    """Repeat a batch of 500 contacts. P0 and P1 have one unresolved item each."""
    assert size >= 500 and size % 500 == 0
    with db:
        db.execute("INSERT INTO accounts(account_id,network) VALUES('wx','WeChat')")
        ages = (10, 10, 10, 3600, 10 if roles else 8 * 86400)
        for p, (count, age_s) in enumerate(zip(MIX, ages, strict=True)):
            rows = [(f"P{p}-{n:05}",) for n in range(count * (size // 500))]
            db.executemany("INSERT INTO chats(account_id,id,kind) VALUES('wx',?,'single')", rows)
            db.executemany(
                """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)
                VALUES('wx',?,'1',?,?,?,0,'TEXT','sample')""",
                [(cid, BASE - age_s * 1000, START.isoformat(), cid) for (cid,) in rows],
            )
        db.execute("INSERT INTO people(person_id,alias) SELECT id,id FROM chats")
        db.execute("INSERT INTO person_tags SELECT person_id,'classmate',0 FROM people")
        db.execute("INSERT INTO identities SELECT 'wx',person_id,person_id,0 FROM people")
        social_lifecycle.enable(db, BASE - 60_000)
        db.execute("""INSERT INTO social_inputs(msg_pk,person_id,account_id,chat_id,bound_ms,
                   ts,direction,valid,state,dirty)
                   SELECT msg_pk,sender_id,'wx',chat_id,0,ts,'peer',1,'done',0
                   FROM messages WHERE substr(chat_id,1,2) IN ('P0','P1')""")
        db.execute("""INSERT INTO social_grants(id,person_id,account_id,chat_id,sender_id,
                   bound_ms,version,policy_version,capabilities,wait_minutes,daily_cap,
                   allow_night,approved_ms,expires_ms)
                   SELECT msg_pk,person_id,'wx',chat_id,person_id,0,1,1,'["reply.create"]',
                   120,8,0,ts-1000,ts+86400000 FROM social_inputs WHERE chat_id LIKE 'P0-%'""")
        db.execute("""INSERT INTO social_windows(person_id,account_id,chat_id,bound_ms,
                   grant_id,first_pk,start_ms,due_ms,state,updated_ms)
                   SELECT person_id,'wx',chat_id,0,msg_pk,msg_pk,ts,ts+7200000,'open',ts
                   FROM social_inputs WHERE chat_id LIKE 'P0-%'""")
        db.execute("""INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,
                   kind,phase,origin,last_ts,revision,updated_ms)
                   SELECT person_id,'wx',chat_id,0,'game','requested',msg_pk,ts,1,ts
                   FROM social_inputs WHERE chat_id LIKE 'P1-%'""")
        if roles:
            db.execute("""UPDATE person_tags SET tag_id=CASE
               WHEN substr(person_id,1,2) IN ('P1','P2','P3') THEN 'leader'
               WHEN person_id LIKE 'P4-%' AND substr(person_id,-1) IN ('0','1','2') THEN 'family'
               WHEN person_id LIKE 'P4-%' AND substr(person_id,-1) IN ('3','4','5') THEN 'close_friend'
               ELSE 'classmate' END""")
            social_buffer.install_roles(db, BASE)
            for (pid,) in db.execute(
                "SELECT person_id FROM person_tags WHERE tag_id='leader'"
            ).fetchall():
                approval = social_grants.preview(
                    db,
                    {
                        "person_id": pid,
                        "account_id": "wx",
                        "chat_id": pid,
                        "capabilities": ["leader.create"],
                        "expires_ms": BASE + 86400000,
                        "execution": "simulation",
                    },
                    BASE,
                )
                social_grants.approve(db, approval["token"], BASE)
        else:
            social_buffer.install(db, BASE)
    queues.tick(db, BASE, limit=size)
    assert not db.execute("PRAGMA foreign_key_check").fetchone()


def contention(*, roles=True):
    """A sleeping DM wakes immediately, while an overdue check can overtake new work."""
    with closing(Archive(":memory:")) as store:
        db = store.db
        seed(db, 500, roles=roles)
        now = BASE + 1
        with db:
            db.execute("UPDATE social_db_schedule SET next_poll_ms=? WHERE chat_id='P3-00000'", (now,))
            for _ in range(4):
                queues.wake(db, "wx", "P4-00000", now)
        assert queues.tick(db, now, limit=1) == 1
        assert db.execute("SELECT person_id FROM social_db_checks").fetchall()[0][0] == "P4-00000"
        assert queues.backlog(db, now) == (1, 0)
        with db:
            db.execute(
                "UPDATE social_db_schedule SET queued_ms=? WHERE chat_id='P3-00000'", (now - 120001,)
            )
            queues.wake(db, "wx", "P4-00001", now + 1)
        queues.tick(db, now + 1, limit=1)
        assert (
            db.execute("SELECT person_id FROM social_db_checks ORDER BY id DESC LIMIT 1").fetchone()[0]
            == "P3-00000"
        )
        return {"wake_preempted_due": True, "duplicate_wakes_merged": True, "overdue_promoted": True}


def benchmark(size, seconds, *, roles=True):
    with closing(Archive(":memory:")) as store:
        db = store.db
        seed(db, size, roles=roles)
        groups = {
            f"P{p}": n
            for p, n in db.execute("SELECT priority,count(*) FROM social_db_schedule GROUP BY priority")
        }
        assert [groups[f"P{i}"] for i in range(5)] == [count * (size // 500) for count in MIX]
        start = time.perf_counter()
        total = 0
        for i in range(1, seconds + 1):
            total += queues.tick(db, BASE + 1000 * i)
        elapsed = time.perf_counter() - start
        waits = {}
        for p, delay in db.execute("SELECT priority,wait_ms FROM social_db_checks"):
            waits.setdefault(f"P{p}", []).append(delay)
        assert sum(map(len, waits.values())) == total
        assert not db.execute("SELECT 1 FROM social_db_checks WHERE analysis_queued>0").fetchone()
        assert not db.execute("SELECT 1 FROM social_apple_jobs").fetchone()
        assert not db.execute("SELECT 1 FROM social_db_checks WHERE person_id LIKE 'P4-%'").fetchone()
        assert not db.execute("SELECT 1 FROM social_inputs WHERE state!='done'").fetchone()
        if seconds >= 3900:
            assert db.execute("SELECT count(DISTINCT person_id) FROM social_db_checks").fetchone()[
                0
            ] == size - MIX[4] * (size // 500)
        return {
            "profile": "roles" if roles else "legacy",
            "contacts": size,
            "seconds": seconds,
            "initial_queues": groups,
            "database_checks": total,
            "sleeping_periodic_checks": 0,
            "analysis_queued": 0,
            "tick_wall_ms": round(elapsed * 1000),
            "queues": {
                label: {
                    "checks": len(delays),
                    "p95_wait_ms": sorted(delays)[(95 * len(delays) - 1) // 100],
                    "max_wait_ms": max(delays),
                }
                for label, delays in sorted(waits.items())
            },
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sizes", type=int, choices=(500, 1000, 5000), nargs="+", default=[500, 1000, 5000]
    )
    parser.add_argument("--seconds", type=int, default=3900, help="simulated duration, 30 to 6000 s")
    parser.add_argument("--legacy", action="store_true", help="simulate the 1.9.0 profile")
    args = parser.parse_args()
    if not 30 <= args.seconds <= 6000:
        parser.error("select a duration between 30 and 6000 s")
    print(json.dumps({"contention": contention(roles=not args.legacy)}), flush=True)
    for size in args.sizes:
        print(json.dumps(benchmark(size, args.seconds, roles=not args.legacy)), flush=True)


if __name__ == "__main__":
    main()
