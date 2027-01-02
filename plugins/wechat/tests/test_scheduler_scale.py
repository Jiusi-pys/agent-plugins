"""The complete 65-minute matrix is available as an offline benchmark."""

import runpy
from pathlib import Path
from unittest.mock import patch

bench = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "benchmark_scheduler.py"))


def test_periodic_database_checks_do_not_request_network_or_inference():
    with (
        patch("socket.socket.connect", side_effect=AssertionError("Network disabled")),
        patch("subprocess.run", side_effect=AssertionError("Model and external tools disabled")),
    ):
        result = bench["benchmark"](500, 360)
    assert list(result["initial_queues"].values()) == [3, 7, 20, 170, 300]
    assert result["queues"]["P0"]["checks"] == 3 * 12
    assert result["queues"]["P1"]["checks"] == 7
    assert result["database_checks"] == 43
    assert result["sleeping_periodic_checks"] == result["analysis_queued"] == 0


def test_wake_preemption_merge_and_aging():
    result = bench["contention"]()
    assert (
        result["wake_preempted_due"] and result["duplicate_wakes_merged"] and result["overdue_promoted"]
    )


def test_legacy_profile_remains_opt_in():
    result = bench["benchmark"](500, 360, roles=False)
    assert result["profile"] == "legacy" and result["database_checks"] == 43
    assert result["analysis_queued"] == 0
