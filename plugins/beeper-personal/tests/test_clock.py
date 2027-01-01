"""Exercise a real clock and two successive worker processes against the fake HTTP adapter."""

import multiprocessing
import time
from contextlib import contextmanager

from fake_beeper import CHAT, fake_beeper

from beeper_personal.__main__ import run_worker
from beeper_personal.beeper import Beeper
from beeper_personal.queue import Queue, stamp


def worker(url, token, path):
    run_worker(Beeper(url, token), Queue(path), {"WeChat"})


@contextmanager
def running(url, token, q):
    p = multiprocessing.get_context("spawn").Process(target=worker, args=(url, token, q.path))
    p.start()
    try:
        yield p
    finally:
        p.terminate()
        p.join(timeout=5)
        if p.is_alive():
            p.kill()
            p.join()


def wait_for(predicate, process, timeout=12):
    end = time.monotonic() + timeout
    while not predicate():
        assert process.is_alive()
        assert time.monotonic() < end
        time.sleep(0.05)


def test_worker_restart_before_deadline(tmp_path):
    q = Queue(tmp_path / "clock.db")
    with fake_beeper() as (url, token, sent):
        with running(url, token, q) as p:
            wait_for(lambda: q.status()["worker_alive"], p)
            due = q.now() + 4
            draft = q.preview(CHAT, "scheduled", stamp(due))
            job = q.confirm(draft["draft_id"])
        assert job["state"] == "queued" and not sent
        with running(url, token, q) as p:
            wait_for(lambda: q.get(job["id"])["state"] == "sent", p)
            assert q.now() >= due
            assert len(sent) == 1
            assert [x["state"] for x in q.history(job["id"])] == [
                "sent",
                "pending",
                "sending",
                "checking",
                "queued",
            ]
            assert q.confirm(draft["draft_id"])["state"] == "sent"
            assert len(sent) == 1
