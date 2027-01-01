from concurrent.futures import ThreadPoolExecutor

import pytest
from fake_beeper import CHAT, fake_beeper

from beeper_personal.beeper import Beeper, BeeperError, BeeperSendFailed, Unavailable
from beeper_personal.queue import Queue, parse_time, stamp

NET = {"WeChat"}


@pytest.fixture
def ctx(tmp_path):
    now = [1900000000]
    q = Queue(tmp_path / "jobs.db", lambda: now[0])
    with fake_beeper() as (url, token, sent):
        api = Beeper(url, token)
        yield q, now, api, sent
        api.close()


def add(q, delay=None):
    preview = q.preview(CHAT, "test", stamp(q.now() + delay) if delay else None)
    return q.confirm(preview["draft_id"])["id"]


def test_network_disabled_after_preview(ctx):
    q, _, _, _ = ctx
    draft = q.preview(CHAT, "test")
    with pytest.raises(ValueError):
        q.confirm(draft["draft_id"], set())
    assert q.jobs() == []


def test_retry_only_safe_reads(ctx, monkeypatch):
    q, now, api, sent = ctx
    job = add(q)

    def disconnected(*args):
        raise Unavailable("temporary")

    with monkeypatch.context() as patch:
        patch.setattr(api, "resolve", disconnected)
        q.tick(api, NET)
        assert q.get(job)["state"] == "queued"
        assert not q.tick(api, NET)
    now[0] += 10
    q.tick(api, NET)
    q.tick(api, NET)
    assert q.get(job)["state"] == "sent" and len(sent) == 1


def test_time():
    assert parse_time("2030-08-05 12:00") == parse_time("2030-08-05T04:00:00Z")
    with pytest.raises(ValueError):
        parse_time("2030-08-05")


def test_no_duplicates(ctx):
    q, _now, api, sent = ctx
    draft = q.preview(CHAT, "hello")
    assert not q.tick(api, NET)
    with ThreadPoolExecutor(max_workers=5) as pool:
        ids = list(pool.map(lambda _: q.confirm(draft["draft_id"])["id"], range(10)))
        assert len(set(ids)) == 1
        list(pool.map(lambda _: q.tick(api, NET), range(10)))
    q.tick(api, NET)
    job = q.confirm(draft["draft_id"])
    assert job["state"] == "sent" and len(sent) == 1
    assert job["pending_id"] == "m1" and job["message_id"] == "final-1"


def test_restart_and_receipt_recovery(ctx):
    q, now, api, sent = ctx
    jid = add(q, 20)
    assert not q.tick(api, NET)
    now[0] += 20
    reopened = Queue(q.path, q.clock)
    reopened.tick(api, NET)
    assert reopened.get(jid)["state"] == "pending"
    Queue(q.path, q.clock).tick(api, NET)
    assert len(sent) == 1
    assert [e["state"] for e in q.history(jid)] == ["sent", "pending", "sending", "checking", "queued"]


def test_expired_preview_and_jobs(ctx):
    q, now, api, sent = ctx
    jid = add(q, 20)
    draft = q.preview(CHAT, "x")
    now[0] += 601
    with pytest.raises(ValueError):
        q.confirm(draft["draft_id"])
    with pytest.raises(ValueError):
        q.preview(CHAT, "x", stamp(q.now()))
    q.tick(api, NET)
    assert q.get(jid)["state"] == "expired" and not sent


def test_crash_before_post_fails_closed(ctx):
    q, now, api, sent = ctx
    jid = add(q)
    row = q.claim()
    assert q.transition(row, "checking", "sending")
    now[0] += 95
    q.tick(api, NET)
    assert not sent and q.get(jid)["state"] == "unknown"


def test_interrupted_check_fences_old_worker(ctx):
    q, now, _api, _sent = ctx
    jid = add(q)
    stale = q.claim()
    now[0] += 95
    fresh = q.claim()
    assert not q.transition(stale, "checking", "sending")
    assert q.transition(fresh, "checking", "sending")
    assert q.get(jid)["state"] == "sending"


def test_stale_edits_cancel(ctx):
    q, now, api, sent = ctx
    jid = add(q, 100)
    edit = q.get(jid)
    previews = [q.preview(CHAT, s, edit["due"], edit) for s in ("a", "b")]
    assert q.confirm(previews[0]["draft_id"])["text"] == "a"
    with pytest.raises(ValueError):
        q.confirm(previews[1]["draft_id"])
    assert q.cancel(jid) == q.cancel(jid)
    now[0] += 101
    assert not q.tick(api, NET) and not sent


@pytest.mark.parametrize("fault", ["removed", "renamed", "post", "failed", "timeout"])
def test_fail_closed(ctx, monkeypatch, fault):
    q, now, api, sent = ctx
    jid = add(q)

    def error(*args):
        raise BeeperError("lost")

    def fail(*args):
        raise BeeperSendFailed("failed")

    if fault == "renamed":
        monkeypatch.setattr(api, "resolve", lambda *_: {**CHAT, "title": "Other"})
    if fault == "post":
        monkeypatch.setattr(api, "send", error)
    if fault == "failed":
        monkeypatch.setattr(api, "confirm", fail)
    if fault == "timeout":
        monkeypatch.setattr(api, "confirm", lambda *_: None)
    q.tick(api, set() if fault == "removed" else NET)
    now[0] += 200
    q.tick(api, NET)
    q.tick(api, NET)
    assert q.get(jid)["state"] == ("unknown" if fault in ("post", "timeout") else "failed")
    assert len(sent) == int(fault in ("failed", "timeout"))
