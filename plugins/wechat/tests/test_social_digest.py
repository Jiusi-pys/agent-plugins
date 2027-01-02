"""Synthetic private chats, fake Telegram owner and Mac. No network or real account."""

import json
from unittest.mock import Mock

import pytest
import test_social_lifecycle as life

from beeper_personal import social_digest as digest
from beeper_personal import social_triage
from beeper_personal.followup_store import connect

pytest_plugins = ("test_wechat_listener",)
demo = life.demo
DAY = "2031-01-02"
NIGHT = life.T + 4 * 3600


@pytest.fixture
def worker(demo, monkeypatch):
    d = demo
    with d.db:
        digest.configure(d.db, d.clock(), mode="telegram", hour=22)
    d.send_report = Mock(return_value={"ok": True, "status": "sent", "mirrored": True})
    d.feedback = Mock(return_value=[])
    d.mac = Mock(return_value={"status": "pending"})
    d.receipt = Mock(return_value={"status": "created"})
    d.bridge = Mock(return_value={"ready": True, "social_writable": True, "binding": "a" * 32})
    monkeypatch.setattr(digest.apple_actions, "apple_status", d.bridge)
    monkeypatch.setattr(digest.apple_actions, "create_reminder", d.mac)
    monkeypatch.setattr(digest.apple_actions, "reminder_status", d.receipt)
    monkeypatch.setattr(digest, "_feedback", lambda *_: pytest.fail("No live session"))
    monkeypatch.setattr(social_triage, "_send", lambda *_: pytest.fail("No real reports"))

    def tick(seconds=0):
        d.now[0] = NIGHT + seconds
        digest.run_due(d.db, d.path.parent, clock=d.clock, send=d.send_report, read=d.feedback)
        return digest.overview(d.db, DAY, now_ms=d.clock(), private=True)

    d.tick = tick
    d.command = {
        "day": DAY,
        "number": 1,
        "issued_ms": (NIGHT + 10) * 1000,
        "due_ms": (NIGHT + 50000) * 1000,
    }
    return d


def test_private_local_counts_and_owner_handoff(worker):
    d = worker
    d.send("a", "secret_received", 0)
    d.send("b", "secret_reply", 1, owner=True)
    d.send("c", "secret_again", 2)
    d.send("c", "secret_again", 2)
    assert d.tick(-1)["state"] == "preview"
    d.send_report.assert_not_called()
    view = d.tick()
    assert view["state"] == "sent" and view["mirrored"]
    assert view["counts"] == {
        "contacts": 1,
        "inbound": 2,
        "outbound": 1,
        "replied": 1,
        "pending": 1,
        "apple_created": 0,
        "apple_completed": 0,
    }
    (item,) = view["items"]
    assert item["status"] == "open" and item["kind"] == "reply" and item["number"] == 1
    message = d.send_report.call_args.args[0]
    assert message["report_id"] == "digest:" + DAY
    assert item["title"] in message["text"] and "secret" not in message["text"]
    assert "secret" not in d.db.execute("SELECT payload FROM social_digest_reports").fetchone()[0]
    with connect(d.path) as db:
        masked = digest.overview(db, now_ms=d.clock())
        assert set(masked["items"][0]) == {"number", "kind", "last_ms", "status", "due_ms"}
        assert item["title"] not in json.dumps(masked, ensure_ascii=False)
    d.mac.assert_not_called()
    d.feedback.return_value = [d.command, d.command]
    assert d.tick(20)["items"][0]["status"] == "requested"
    d.mac.assert_called_once()
    d.receipt.assert_not_called()
    assert d.mac.call_args.kwargs["title"] == item["title"]
    assert d.mac.call_args.kwargs["binding"] == "a" * 32
    assert d.mac.call_args.kwargs["due_ms"] == d.command["due_ms"]
    receipt = d.tick(55)["items"][0]
    assert receipt["status"] == "reminded" and receipt["due_ms"] == d.command["due_ms"]
    d.tick(90)
    d.mac.assert_called_once()
    d.send_report.assert_called_once()


@pytest.mark.parametrize("mode", ["off", "local"])
def test_telegram_absent_modes(worker, mode):
    d = worker
    d.send("a", "hello", 0)
    with d.db:
        digest.configure(d.db, d.clock(), mode=mode)
    result = d.tick()
    assert result["state"] == ("local" if mode == "local" else "preview")
    d.tick(500)
    d.send_report.assert_not_called()
    d.feedback.assert_not_called()
    d.mac.assert_not_called()


@pytest.mark.parametrize("tag", ["merchant", "stranger"])
def test_exclusion_before_report(worker, tag):
    d = worker
    d.send("a", "sensitive", 0)
    with d.db:
        d.db.execute("DELETE FROM person_tags")
        d.db.execute("INSERT INTO person_tags VALUES (?,?,0)", (d.person, tag))
    view = d.tick()
    assert not any(view["counts"].values()) and view["items"] == []
    d.feedback.assert_not_called()


@pytest.mark.parametrize(
    "change", ["reply", "withdrawn", "muted", "renamed", "new", "disabled", "stale"]
)
def test_stale_owner_command_rejected(worker, change):
    d = worker
    d.send("a", "hello", 0)
    assert d.tick()["items"][0]["status"] == "open"
    if change in ("reply", "new"):
        d.send("b", "other", 4 * 3600 + 1, owner=change == "reply")
    with d.db:
        if change == "muted":
            d.db.execute("UPDATE people SET muted=1")
        if change == "withdrawn":
            d.db.execute("UPDATE social_inputs SET valid=0")
        if change == "renamed":
            d.db.execute("UPDATE people SET alias='Changed'")
        if change == "disabled":
            digest.configure(d.db, d.clock(), mode="local")
    d.feedback.return_value = [d.command]
    result = d.tick(620 if change == "stale" else 20)
    if change not in ("disabled", "stale"):
        assert result["items"][0]["status"] == "handled"
    d.mac.assert_not_called()


def test_no_retroactive_delivery_and_future_day_validation(worker):
    d = worker
    with d.db:
        digest.configure(d.db, d.clock(), mode="off")
        digest.configure(d.db, (NIGHT + 10) * 1000, mode="telegram")
    assert d.tick(20)["state"] == "preview"
    d.send_report.assert_not_called()
    with pytest.raises(ValueError):
        digest.overview(d.db, "2031-01-03", now_ms=d.clock())
    with pytest.raises(ValueError):
        digest.overview(d.db, "20310101", now_ms=d.clock())


def test_no_replay_after_ambiguous_delivery(worker):
    d = worker
    d.send("a", "hello", 0)
    d.send_report.side_effect = TimeoutError()
    assert d.tick()["state"] == "unknown"
    assert d.tick(500)["state"] == "unknown"
    d.send_report.assert_called_once()
    d.feedback.assert_not_called()


def test_unavailable_before_delivery_only(worker):
    d = worker
    d.send_report.side_effect = [{"status": "unavailable"}, {"status": "sent", "ok": True}]
    assert d.tick()["state"] == "unavailable"
    d.tick(20)
    d.send_report.assert_called_once()
    assert d.tick(301)["state"] == "sent"
    assert d.send_report.call_count == 2


def test_validation_and_unknown_apple_receipt(worker):
    d = worker
    d.send("a", "hello", 0)
    d.tick()
    d.feedback.return_value = [
        d.command | bad
        for bad in (
            {"day": "2031-01-01"},
            {"number": True},
            {"number": 0},
            {"number": 99},
            {"issued_ms": NIGHT * 1000},
            {"due_ms": NIGHT * 1000},
            {"title": "fake"},
        )
    ]
    d.tick(10)
    d.mac.assert_not_called()
    d.feedback.return_value = [d.command]
    d.bridge.return_value["social_writable"] = False
    d.tick(20)
    d.mac.assert_not_called()
    d.bridge.return_value["social_writable"] = True
    d.mac.return_value = {"status": "unknown"}
    assert d.tick(50)["items"][0]["status"] == "review"
    d.tick(100)
    d.mac.assert_called_once()


def test_real_eventkit_queue_in_temporary_directory(demo, monkeypatch):
    """Use the actual durable one-shot queue, a synthetic paired poll, and no network."""
    from datetime import UTC, datetime

    apple = digest.apple_actions
    d = demo
    path = d.path.parent
    with d.db:
        digest.configure(d.db, d.clock(), "telegram")
    d.send("a", "hello", 0)
    d.now[0] = NIGHT
    monkeypatch.setattr(apple, "_now", d.clock)
    send = Mock(return_value={"ok": True, "status": "sent"})
    read = Mock(return_value=[])

    def tick():
        digest.run_due(d.db, path, clock=d.clock, send=send, read=read)
        return digest.overview(d.db, DAY, private=True, now_ms=d.clock())["items"][0]

    chosen = tick()
    assert chosen["status"] == "open"
    d.now[0] += 3 * 3600
    slot = apple.open_poll(
        path,
        {
            "bridge_version": apple.VERSION,
            "checked_at": datetime.fromtimestamp(d.clock() / 1000, UTC).isoformat(),
            "authorization": "full",
            "accessible_lists": 2,
            "writable_lists": 2,
            "icloud_lists": 2,
            "social_writable": True,
            "binding": "b" * 32,
            "write_enabled": True,
        },
    )
    assert apple.claim(path, slot) is None
    due = d.clock() + 3600000
    read.return_value = [{"day": DAY, "number": 1, "issued_ms": d.clock(), "due_ms": due}]
    assert tick()["status"] == "requested"
    item = apple.claim(path, slot)
    assert item["title"] == chosen["title"] and item["binding"] == "b" * 32 and item["due_ms"] == due
    assert apple.receipt(path, item["delivery"], "created")
    assert tick()["status"] == "reminded"
    assert not apple.claim(path, slot)
    send.assert_called_once()
    assert digest.overview(d.db, now_ms=d.clock())["counts"]["apple_created"] == 1


def test_existing_automatic_window_is_not_a_new_apple_action(worker):
    d = worker
    d.authorize()
    d.send("m", "hello", 0)
    d.check(0)
    with d.db:
        d.db.execute("UPDATE social_grants SET policy_version=2")
        d.db.execute(
            "INSERT INTO social_apple_grants(grant_id,binding) SELECT id,? FROM social_grants",
            ("a" * 32,),
        )
    assert d.tick()["items"][0]["status"] == "requested"
    d.feedback.return_value = [d.command]
    d.tick(45)
    d.mac.assert_not_called()
    d.feedback.assert_not_called()


def test_local_event_merge_and_no_chats_in_report(worker):
    d = worker
    d.send("m", "hello", 0)
    with d.db:
        d.db.execute("""INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,kind,phase,
            origin,last_ts,revision,updated_ms)
            SELECT person_id,account_id,chat_id,bound_ms,'game','proposed',msg_pk,ts,1,ts FROM social_inputs""")
    view = d.tick()
    (item,) = view["items"]
    assert item["kind"] == "event" and "游戏邀约" in item["title"]
    assert "游戏邀约 1 件" in d.send_report.call_args.args[0]["text"]
    with d.db:
        d.db.execute("UPDATE social_events SET revision=2")
    d.feedback.return_value = [d.command]
    d.tick(15)
    d.mac.assert_not_called()


def test_repeated_inbound_stays_in_same_episode_until_owner_replies(worker):
    d = worker
    d.send("a", "hello", 0)
    d.tick()
    d.feedback.return_value = [d.command]
    d.mac.return_value = {"status": "created"}
    d.tick(20)
    d.send("b", "still there?", 4 * 3600 + 86400 - 10)
    d.tick(86400)
    assert digest.overview(d.db, now_ms=d.clock())["items"][0]["status"] == "reminded"
    d.mac.assert_called_once()
    d.send("c", "yes", 4 * 3600 + 86400 + 1, owner=True)
    d.send("d", "new", 4 * 3600 + 2 * 86400 - 20)
    d.tick(2 * 86400)
    assert digest.overview(d.db, now_ms=d.clock())["items"][0]["status"] == "open"


def test_concurrent_workers_claim_once(worker):
    from concurrent.futures import ThreadPoolExecutor

    d = worker
    d.send("a", "secret", 0)
    d.now[0] = NIGHT

    def check(_):
        with connect(d.path, write=True) as db:
            digest.run_due(db, d.path.parent, clock=d.clock, send=d.send_report, read=d.feedback)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(check, range(3)))
        d.send_report.assert_called_once()
        d.feedback.return_value = [d.command]
        d.now[0] += 10
        list(pool.map(check, range(3)))
    d.mac.assert_called_once()


def test_prefilter_never_authorizes_an_unverified_command(tmp_path, monkeypatch):
    import sqlite3
    import subprocess
    from contextlib import closing

    monkeypatch.setattr(social_triage, "SCRIPTS", tmp_path / "scripts")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    now = NIGHT * 1000
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as db:
        db.executescript("""CREATE TABLE sessions(id,source,profile_name,chat_type,user_id,chat_id,archived,ended_at);
            CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id,active,role,timestamp,content);
            INSERT INTO sessions VALUES(1,'telegram','social','dm','abc','abc',0,NULL);""")
        db.execute("INSERT INTO messages VALUES(1,1,1,'assistant',?,'社交提醒 x')", (NIGHT,))
        assert not digest._feedback(now)
        run.assert_not_called()
        db.execute("UPDATE messages SET role='user'")
        run.return_value.stdout = b'{"ok":true,"status":"unavailable","commands":[{}]}'
        assert not digest._feedback(now)
        run.return_value.stdout = b'{"ok":true,"status":"verified","commands":[{}]}'
        assert digest._feedback(now) == [{}]
        assert run.call_args.args[0][-1] == "--digest-feedback"
        assert run.call_args.kwargs["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("unresolved", ["ingress", "hint", "buffered", "running", "queued", "dirty"])
def test_feedback_waits_for_unresolved_chat_and_rechecks(worker, unresolved):
    d = worker
    with d.db:
        digest.social_buffer.install(d.db, d.clock())
    d.send("incoming", "still open", 0)
    d.check(0)
    assert d.tick()["items"][0]["status"] == "open"
    d.feedback.return_value = [d.command]
    d.check(4 * 3600 + 20)
    with d.db:
        if unresolved == "ingress":
            d.db.execute(
                "INSERT INTO social_ingress VALUES('a','chat','new',?,'message.upserted',?)",
                (d.clock(), d.clock() + 30000),
            )
        elif unresolved == "hint":
            d.db.execute("INSERT INTO social_poll_pending VALUES('a','chat','new',1)")
        elif unresolved == "dirty":
            d.db.execute("UPDATE social_inputs SET dirty=1")
        else:
            d.db.execute("UPDATE social_inputs SET state=?", (unresolved,))
    d.tick(22)
    d.bridge.assert_not_called()
    d.mac.assert_not_called()
    assert not d.db.execute("SELECT 1 FROM social_digest_feedback").fetchone()
    with d.db:
        d.db.execute("DELETE FROM social_ingress")
        d.db.execute("DELETE FROM social_poll_pending")
        d.db.execute("UPDATE social_inputs SET state='local',dirty=0")
    d.check(4 * 3600 + 45)
    d.tick(46)
    d.mac.assert_called_once()


def test_only_post_command_verification_may_authorize_feedback(worker):
    d = worker
    with d.db:
        digest.social_buffer.install(d.db, d.clock())
    d.send("incoming", "still open", 0)
    d.check(0)
    d.tick()
    d.feedback.return_value = [d.command]
    # Recent but before the instruction. A targeted proof is required.
    d.check(4 * 3600 + 5)
    with d.db:
        d.db.execute(
            """INSERT INTO social_schedule(account_id,chat_id,person_id,priority,reason,next_poll_ms)
            VALUES ('a','chat',?,3,'fixture',?)""",
            (d.person, d.clock() + 600000),
        )
    d.tick(15)
    d.mac.assert_not_called()
    assert d.db.execute("SELECT queued_ms FROM social_schedule").fetchone()[0] == d.clock()
    # The API confirmation reveals an owner reply and the command expires unused.
    d.send("answer", "resolved", 4 * 3600 + 17, owner=True)
    d.check(4 * 3600 + 25)
    assert d.tick(27)["items"][0]["status"] == "handled"
    d.mac.assert_not_called()


def test_same_person_two_chats_only_one_reply_reminder(worker):
    from beeper_personal import social_lifecycle

    d = worker
    d.send("m", "hello", 0)
    with d.db:
        d.db.execute("INSERT INTO chats(account_id,id,kind) VALUES('a','second','single')")
        r = d.db.execute(
            """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)
            VALUES ('a','second','other',?,'2031-01-02T18:00:01+08:00','friend',0,'TEXT','test')
            RETURNING *""",
            (d.clock() + 1000,),
        ).fetchone()
        social_lifecycle.capture(d.db, r, d.clock() + 1000)
    assert len(d.tick()["items"]) == 2
    d.feedback.return_value = [d.command, d.command | {"number": 2}]
    d.tick(20)
    d.mac.assert_called_once()
    assert d.db.execute("SELECT COUNT(*) FROM social_digest_feedback").fetchone()[0] == 1


def test_previous_unfinished_automatic_item_blocks_feedback(worker):
    d = worker
    with d.db:
        digest.social_buffer.install(d.db, d.clock())
    d.authorize()
    d.send("a", "hello", 0)
    d.check(300)
    d.send("answered", "ok", 310, owner=True)
    d.check(310)
    d.send("b", "new", 320)
    d.check(320)
    assert d.tick()["items"][0]["status"] == "open"
    d.feedback.return_value = [d.command]
    d.check(4 * 3600 + 20)
    # A late real Apple receipt for a previous reply window arrives after the report.
    with d.db:
        d.db.execute("UPDATE social_effects SET state='created' WHERE capability='reply.create'")
        d.db.execute("UPDATE social_effects SET state='expired' WHERE capability='reply.complete'")
    assert d.tick(22)["items"][0]["status"] == "review"
    d.mac.assert_not_called()


def test_reply_reservation_blocks_automatic_duplicates_until_reply(worker):
    d = worker
    with d.db:
        digest.social_buffer.install(d.db, d.clock())
    d.send("original", "hello", 0)
    d.check(0)
    d.tick()
    d.feedback.return_value = [d.command]
    d.mac.return_value = {"status": "created"}
    d.check(4 * 3600 + 20)
    d.tick(22)
    assert digest.social_buffer.open_reply(d.db, d.person) == {
        "status": "reminded",
        "due_ms": d.command["due_ms"],
    }
    assert not digest.social_buffer.open_reply(d.db, d.person, NIGHT * 1000)
    d.authorize()
    d.send("repeat", "hello again", 4 * 3600 + 30)
    d.check(4 * 3600 + 330)
    assert d.db.execute("SELECT state FROM social_windows").fetchone()[0] == "merged"
    assert not d.effects()
    d.send("answer", "reply", 4 * 3600 + 340, owner=True)
    d.check(4 * 3600 + 340)
    assert not digest.social_buffer.has_unfinished(d.db, d.person, -1)
    d.send("next", "new topic", 4 * 3600 + 350)
    d.check(4 * 3600 + 650)
    assert d.effects() == [("reply.create", "simulated")]


@pytest.mark.parametrize(
    "release", ["failed", "unavailable", "expired", "withdrawn", "rebound", "event"]
)
def test_failed_unbound_or_non_reply_items_never_block_new_reply_windows(worker, release):
    d = worker
    d.send("incoming", "hello", 0)
    if release == "event":
        with d.db:
            d.db.execute("""INSERT INTO social_events(person_id,account_id,chat_id,bound_ms,kind,phase,
               origin,last_ts,revision,updated_ms)
               SELECT person_id,account_id,chat_id,bound_ms,'meal','proposed',msg_pk,ts,1,ts FROM social_inputs""")
    d.tick()
    d.feedback.return_value = [d.command]
    d.mac.return_value = {
        "status": release if release in ("failed", "unavailable", "expired") else "created"
    }
    d.tick(20)
    d.mac.assert_called_once()
    with d.db:
        if release == "withdrawn":
            d.db.execute("UPDATE messages SET deleted=1 WHERE id='incoming'")
        elif release == "rebound":
            d.db.execute("UPDATE identities SET enabled_since_ms=enabled_since_ms+1")
    assert not digest.social_buffer.open_reply(d.db, d.person)
    assert not digest.social_buffer.has_unfinished(d.db, d.person, -1)
    d.tick(50)
    d.mac.assert_called_once()
