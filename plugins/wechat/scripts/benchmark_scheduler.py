"""Offline queue benchmark. Run from the plugin root with
PYTHONPATH=src .venv/bin/python scripts/benchmark_scheduler.py

Only the in-memory archive, fake Beeper and a simulated clock are used. Each
Sync step has a 50 ms budget, matching the reader's nominal sleep with no I/O
latency. This measures queue behavior and head reads, not live HTTP latency.
The initial full reconnect scan and the contention probe are separate.
To repeat the fixed-interval control run, put the v1.7.0 src directory on
PYTHONPATH in place of src and pass --legacy. The nominal baseline assumes
unlimited capacity. The control run actually enforces the 20-step bound.
"""

import argparse
import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta

from beeper_personal import social_lifecycle, social_poll
from beeper_personal.archive import Archive
from beeper_personal.sync import Sync
from beeper_personal.wechat_listener import WeChatInbox

START = datetime.fromisoformat("2031-01-02T10:00:00+08:00")
BASE = int(START.timestamp())
STEPS = 20
MIX = (3, 7, 20, 170, 300)


class Fixture:
    """Repeat batches of 500 synthetic conversations. No model, delivery or live data."""

    def __init__(self, size):
        self.now = BASE
        self.calls = []
        self.catalog = {}
        self.messages = {}
        for priority, (count, age) in enumerate(zip(MIX, (10, 10, 10, 3600, 8 * 86400)), start=1):
            ts = (START - timedelta(seconds=age)).isoformat()
            for i in range(count * (size // 500)):
                cid = f"P{priority}-{i:05}"
                self.catalog[cid] = {
                    "accountID": "wx",
                    "network": "WeChat",
                    "type": "single",
                    "id": cid,
                    "lastActivity": ts,
                }
                self.messages[cid] = {
                    "accountID": "wx",
                    "chatID": cid,
                    "senderID": cid,
                    "id": "1",
                    "type": "TEXT",
                    "timestamp": ts,
                    "isSender": False,
                    "text": "sample",
                }

    def accounts(self):
        return [{"accountID": "wx", "network": "WeChat"}]

    def chat_page(self, aid, cursor):
        return list(self.catalog.values()), None

    def get_chat(self, cid):
        return self.catalog[cid]

    def message_page(self, cid, cursor):
        self.calls.append(cid)
        return [self.messages[cid]], None

    def seed(self, store):
        store.catalog(self, "wx", "WeChat")
        for cid, message in self.messages.items():
            store.upsert(("wx", cid), [message])
        now = BASE * 1000
        with store.db as db:
            social_lifecycle.enable(db, now - 60_000)
            db.execute("INSERT INTO people(person_id,alias) SELECT id,id FROM chats")
            db.execute("INSERT INTO person_tags SELECT person_id,'classmate',0 FROM people")
            db.execute("INSERT INTO identities SELECT 'wx',person_id,person_id,0 FROM people")
            db.execute("""INSERT INTO message_work(msg_pk,change_key,source,enqueued_ms,state)
                          SELECT msg_pk,'initial','catchup',ts,'done' FROM messages""")
            db.execute("""INSERT INTO social_inputs(msg_pk,person_id,account_id,chat_id,bound_ms,
                       ts,direction,valid,state,dirty)
                       SELECT msg_pk,sender_id,'wx',chat_id,0,ts,'peer',1,'done',0
                       FROM messages WHERE substr(chat_id,1,2) IN ('P1','P2')""")
            db.execute("""INSERT INTO social_grants(id,person_id,account_id,chat_id,sender_id,
                       bound_ms,version,policy_version,capabilities,wait_minutes,daily_cap,
                       allow_night,approved_ms,expires_ms)
                       SELECT msg_pk,person_id,'wx',chat_id,person_id,0,1,1,'["reply.create"]',
                       120,8,0,ts-1000,ts+86400000 FROM social_inputs WHERE chat_id LIKE 'P1-%'""")
            db.execute("""INSERT INTO social_windows(person_id,account_id,chat_id,bound_ms,
                       grant_id,first_pk,start_ms,due_ms,state,updated_ms)
                       SELECT person_id,'wx',chat_id,0,msg_pk,msg_pk,ts,ts+7200000,'open',ts
                       FROM social_inputs WHERE chat_id LIKE 'P1-%'""")
            db.execute("""INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,
                       kind,phase,origin,last_ts,revision,updated_ms)
                       SELECT person_id,'wx',chat_id,0,'game','requested',msg_pk,ts,1,ts
                       FROM social_inputs WHERE chat_id LIKE 'P2-%'""")
        sync = Sync(store, self, {"WeChat"}, inbox=WeChatInbox(store))
        sync.event({"type": "subscriptions.updated"})
        for _ in range(len(self.catalog) * 2 + 8):
            if not sync.step():
                break
        assert set(self.calls) == self.catalog.keys(), "reconnect scan did not reach every chat"
        assert not db.execute("PRAGMA foreign_key_check").fetchone()
        return sync


def check_contention(sync):
    """One WebSocket hint per step. Test preemption, fairness and aging separately."""
    api, db = sync.api, sync.store.db
    timer, cold, hot = "P1-00000", "P5-00000", "P5-00001"
    api.now = int(api.now) + 1
    with db:
        changed = db.execute(
            """UPDATE social_schedule SET next_poll_ms=?,queued_ms=NULL
            WHERE account_id='wx' AND chat_id=? AND priority=5""",
            (api.now * 1000, cold),
        ).rowcount
    assert changed == 1
    api.calls.clear()
    for step in range(10 * STEPS):
        api.now = BASE + 1 + step / STEPS
        sync.event({"type": "message.upserted", "chatID": hot, "ids": []})
        sync.step()
        if api.calls and api.calls[-1] == cold:
            break
    assert api.calls and api.calls[0] == hot, "P0 did not preempt an ordinary due check"
    assert cold in api.calls, "background check starved under P0 traffic"
    p0_reads = api.calls.count(hot)
    # Drain the hint that had to yield to the background queue.
    sync.step()
    # A P5 check 301s overdue must be promoted ahead of a newly due P1.
    api.now = int(api.now) + 1
    with db:
        db.executemany(
            """UPDATE social_schedule SET next_poll_ms=?,queued_ms=NULL
            WHERE account_id='wx' AND chat_id=?""",
            [((api.now - 301) * 1000, cold), (api.now * 1000, timer)],
        )
    api.calls.clear()
    for _ in range(4):
        sync.step()
    assert api.calls[:2] == [cold, timer], "background queue did not age"
    return {
        "p0_first": True,
        "p5_served_on_step": step + 1,
        "p5_wait_at_20_steps_per_sec_ms": step * 1000 // STEPS,
        "p0_checks": p0_reads,
        "overdue_p5_preempted_new_p1": True,
    }


def benchmark(size, seconds, *, legacy=False):
    api = Fixture(size)
    with closing(Archive(":memory:", lambda: api.now)) as store:
        sync = api.seed(store)
        reconnect = len(api.calls)
        api.calls.clear()
        db = store.db
        if not legacy:
            groups = {
                f"P{p}": n
                for p, n in db.execute("SELECT lane,count(*) FROM social_schedule GROUP BY lane")
            }
            assert [groups[f"P{i}"] for i in range(1, 6)] == [n * (size // 500) for n in MIX], groups
        for second in range(1, seconds + 1):
            for tick in range(STEPS):
                api.now = BASE + second + tick / STEPS
                if not sync.step():
                    break
        assert not sync.retries, "synthetic reads failed"
        assert not db.execute("SELECT 1 FROM social_apple_jobs").fetchone()
        heads = len(api.calls)
        nominal = size * (seconds // 30)
        reached = Counter(api.calls)
        timers = [reached[cid] for cid in api.catalog if cid.startswith("P1-")]
        result = {
            "contacts": size,
            "seconds": seconds,
            "reconnect_heads": reconnect,
            "periodic_heads": heads,
            "distinct_periodic": len(reached),
            "min_timer_checks": min(timers),
            "old_30s_nominal": nominal,
        }
        if legacy:
            return {**result, "mode": "legacy"}
        if seconds >= 3900:
            assert len(reached) == size, "a complete background cycle did not run"
            assert min(timers) > seconds // 30, "timers checked less often than the old loop"
            assert heads < nominal // 2, "unexpected head volume"
        waits = {}
        for rank, delay in db.execute(
            "SELECT priority,wait_ms FROM social_check_log WHERE at_ms>?", (BASE * 1000,)
        ):
            waits.setdefault(f"P{rank}", []).append(delay)
        assert sum(map(len, waits.values())) == heads, "check log diverged from upstream reads"
        return {
            **result,
            "mode": "adaptive",
            "initial_queues": groups,
            "fewer_vs_nominal_percent": round(100 * (1 - heads / nominal), 2),
            "queues": {
                k: {
                    "heads": len(v),
                    "p95_wait_ms": sorted(v)[(95 * len(v) - 1) // 100],
                    "max_wait_ms": max(v),
                }
                for k, v in sorted(waits.items())
            },
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sizes", type=int, choices=(500, 1000, 5000), nargs="+", default=[500, 1000, 5000]
    )
    parser.add_argument("--seconds", type=int, default=3900, help="simulated duration, 30 to 6000 s")
    parser.add_argument(
        "--legacy",
        action="store_true",
        help="use the v1.7.0 package on PYTHONPATH for the 30s control run",
    )
    args = parser.parse_args()
    if not 30 <= args.seconds <= 6000:
        parser.error("select a duration between 30 and 6000 s")
    if args.legacy:
        if hasattr(social_poll, "schedule"):
            parser.error("--legacy requires v1.7.0 on PYTHONPATH")
    else:
        api = Fixture(500)
        with closing(Archive(":memory:", lambda: api.now)) as store:
            print(json.dumps({"contention": check_contention(api.seed(store))}), flush=True)
    for size in args.sizes:
        print(json.dumps(benchmark(size, args.seconds, legacy=args.legacy)), flush=True)


if __name__ == "__main__":
    main()
