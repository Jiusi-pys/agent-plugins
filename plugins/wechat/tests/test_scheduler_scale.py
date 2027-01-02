"""Short offline integration checks. The full 65-minute matrix is a standalone benchmark."""

import runpy
from contextlib import closing
from pathlib import Path

from beeper_personal.archive import Archive

bench = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "benchmark_scheduler.py"))


def test_idle_queues_do_not_get_repolled_by_the_five_minute_archive_sweep():
    sample = bench["benchmark"](500, 360)
    assert sample["reconnect_heads"] == 500
    assert sample["distinct_periodic"] == 30  # 3 timers + 7 open events + 20 recent conversations
    assert set(sample["queues"]) == {"P1", "P2", "P3"}
    assert sample["min_timer_checks"] == 24
    assert sample["queues"]["P2"]["heads"] == 7 * 12
    assert sample["periodic_heads"] < sample["old_30s_nominal"] / 10


def test_ws_preemption_background_fairness_and_wait_budget_promotion():
    api = bench["Fixture"](500)
    with closing(Archive(":memory:", lambda: api.now)) as store:
        sync = api.seed(store)
        due = [
            row[0] - api.now * 1000
            for row in store.db.execute("SELECT next_poll_ms FROM social_schedule WHERE priority=5")
        ]
        assert len(due) == 300 and len(set(due)) > 100
        assert 1_800_000 <= min(due) < max(due) <= 3_600_000
        result = bench["check_contention"](sync)
    assert result["p0_first"] and result["overdue_p5_preempted_new_p1"]
    assert 1 < result["p5_served_on_step"] <= 16
