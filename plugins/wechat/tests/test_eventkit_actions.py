"""Synthetic private EventKit tests. Only temporary data and a loopback fake Mac."""

import importlib.util
import json
import sqlite3
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPSConnection
from pathlib import Path

import pytest

from beeper_personal import apple_actions as apple

spec = importlib.util.spec_from_file_location(
    "eventkit_private_test", Path(__file__).resolve().parents[1] / "bridge/eventkit/preview.py"
)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
NOW = 1900000000000
BINDING = "c" * 32
REQUEST = {
    "request_id": "a" * 32,
    "title": "仅用于模拟的标题",
    "due_ms": NOW + 3600000,
    "binding": BINDING,
}
COMPLETE = {"request_id": "b" * 32, "origin_id": REQUEST["request_id"], "binding": BINDING}


def report(**fields):
    return {
        "bridge_version": apple.VERSION,
        "checked_at": datetime.fromtimestamp(NOW / 1000, UTC).isoformat(),
        "authorization": "full",
        "accessible_lists": 3,
        "writable_lists": 2,
        "icloud_lists": 1,
        "social_writable": True,
        "binding": BINDING,
        "write_enabled": True,
        **fields,
    }


@pytest.fixture
def clock(monkeypatch):
    current = [NOW]
    monkeypatch.setattr(apple, "_now", lambda: current[0])
    return current


def check(data):
    return apple.reminder_status(data, REQUEST["request_id"])


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"bridge_version": "0.1.0", "write_enabled": False}, "upgrade_required"),
        ({"bridge_version": "0.2.0", "default_writable": True}, "upgrade_required"),
        ({"authorization": "denied", "write_enabled": False}, "unauthorized"),
        ({"social_writable": False}, "no_writable_social"),
        ({"binding": None}, "no_writable_social"),
        ({"binding": "none"}, "no_writable_social"),
        ({"binding": "C" * 32}, "no_writable_social"),
        ({"writable_lists": 0}, "no_writable_social"),
        ({"checked_at": "2000-01-01T00:00:00+00:00"}, "offline"),
        ({"write_enabled": False}, "offline"),
    ],
)
def test_read_only_never_replays(tmp_path, clock, overrides, reason):
    assert not apple.apple_status(tmp_path)["ready"]
    assert check(tmp_path)["status"] == "not_found"
    assert not list(tmp_path.iterdir())
    apple.open_poll(tmp_path, report(**overrides))
    assert apple.apple_status(tmp_path)["reason"] == reason
    assert apple.apple_status(tmp_path)["binding"] is None
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "unavailable"
    next_poll = apple.open_poll(tmp_path, report())
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "unavailable"
    assert apple.claim(tmp_path, next_poll) is None
    assert REQUEST["title"].encode() not in apple._path(tmp_path).read_bytes()


def test_lost_response_no_replay_and_late_receipt(tmp_path, clock):
    poll = apple.open_poll(tmp_path, report())
    assert apple.apple_status(tmp_path)["ready"]
    assert apple.apple_status(tmp_path)["social_writable"]
    assert apple.apple_status(tmp_path)["binding"] == BINDING
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: apple.create_reminder(tmp_path, **REQUEST), range(5)))
    assert {r["status"] for r in results} == {"pending"}
    assert not any(r["created"] for r in results)
    assert not apple.apple_status(tmp_path)["ready"]
    assert apple.apple_status(tmp_path)["binding"] is None
    assert apple.create_reminder(tmp_path, **{**REQUEST, "title": "other"})["status"] == "conflict"
    with ThreadPoolExecutor(max_workers=4) as pool:
        deliveries = list(filter(None, pool.map(lambda _: apple.claim(tmp_path, poll), range(4))))
    assert len(deliveries) == 1
    item = deliveries[0]
    assert {k: item[k] for k in REQUEST} == REQUEST
    assert item["op"] == "create" and item["origin_id"] == REQUEST["request_id"]
    assert check(tmp_path)["status"] == "dispatched"
    assert "delivery" not in check(tmp_path) and "title" not in check(tmp_path)
    assert not apple.receipt(tmp_path, item["request_id"], "created")
    assert not apple.receipt(tmp_path, item["delivery"], "other")
    assert not apple.receipt(tmp_path, item["delivery"], "completed")
    clock[0] += apple.DELIVERY_MS + apple.RECEIPT_MS + 1
    assert check(tmp_path)["status"] == "unknown"
    next_poll = apple.open_poll(tmp_path, report())
    assert not apple.claim(tmp_path, next_poll)
    assert apple.receipt(tmp_path, item["delivery"], "created")
    assert apple.receipt(tmp_path, item["delivery"], "created")
    assert not apple.receipt(tmp_path, item["delivery"], "failed")
    assert check(tmp_path)["created"]
    assert apple.create_reminder(tmp_path, **REQUEST) == check(tmp_path)
    assert not apple.claim(tmp_path, next_poll)
    with closing(sqlite3.connect(apple._path(tmp_path))) as db:
        assert db.execute("SELECT count(*),count(title) FROM requests").fetchone() == (1, 0)
    assert apple._path(tmp_path).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("end", ["close", "deadline", "supersede", "v1", "denied"])
def test_requests_bound_to_live_poll_only(tmp_path, clock, end):
    poll = apple.open_poll(tmp_path, report())
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "pending"
    if end == "close":
        apple.close_poll(tmp_path, poll)
    elif end == "deadline":
        clock[0] += apple.DELIVERY_MS
    elif end == "supersede":
        apple.open_poll(tmp_path, report())
    elif end == "v1":
        apple.open_poll(tmp_path, report(bridge_version="0.1.0", write_enabled=False))
    else:
        apple.open_poll(tmp_path, report(authorization="denied"))
    assert not apple.claim(tmp_path, poll)
    assert check(tmp_path)["status"] == "expired"
    assert not apple.claim(tmp_path, apple.open_poll(tmp_path, report()))


def test_disconnected_expired_or_invalid_submission(tmp_path, clock):
    for args in (
        {"title": ""},
        {"title": "a\nb"},
        {"title": "a" * 201},
        {"due_ms": True},
        {"due_ms": 253402214399000},
        {"request_id": "invalid"},
        {"binding": "none"},
        {"binding": "f" * 33},
        {"binding": None},
    ):
        assert apple.create_reminder(tmp_path, **{**REQUEST, **args})["status"] == "invalid"
    assert not list(tmp_path.iterdir())
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "unavailable"
    poll = apple.open_poll(tmp_path, report())
    assert (
        apple.create_reminder(tmp_path, **{**REQUEST, "due_ms": NOW, "request_id": "b" * 32})["status"]
        == "expired"
    )
    assert apple.claim(tmp_path, poll) is None
    clock[0] += apple.POLL_MS
    assert not apple.apple_status(tmp_path)["ready"]
    assert apple.apple_status(tmp_path)["fresh"]


def test_binding_must_match_at_preview_submission_and_dispatch(tmp_path, clock):
    changed = "d" * 32
    apple.open_poll(tmp_path, report())
    assert apple.apple_status(tmp_path)["binding"] == BINDING
    poll = apple.open_poll(tmp_path, report(binding=changed))
    result = apple.create_reminder(tmp_path, **REQUEST)
    assert result["status"] == "unavailable" and result["reason"] == "binding_changed"
    assert not apple.claim(tmp_path, poll)
    assert apple.create_reminder(tmp_path, **{**REQUEST, "binding": changed})["status"] == "conflict"
    job = {**REQUEST, "request_id": "e" * 32, "binding": changed}
    assert apple.create_reminder(tmp_path, **job)["status"] == "pending"
    (tmp_path / "eventkit/status.json").write_text(json.dumps(report()))
    assert apple.apple_status(tmp_path)["binding"] is None
    assert not apple.claim(tmp_path, poll)
    assert apple.reminder_status(tmp_path, job["request_id"])["status"] == "expired"


def _create(data):
    poll = apple.open_poll(data, report())
    assert apple.create_reminder(data, **REQUEST)["status"] == "pending"
    assert apple.completion_target(data, COMPLETE["origin_id"]) is None
    item = apple.claim(data, poll)
    assert apple.completion_target(data, COMPLETE["origin_id"]) is None
    assert apple.complete_reminder(data, **COMPLETE)["status"] == "invalid"
    assert apple.receipt(data, item["delivery"], "created")


def test_complete_after_due_once_and_no_title_storage(tmp_path, clock):
    origin = COMPLETE["origin_id"]
    assert apple.completion_target(tmp_path, origin) is None
    _create(tmp_path)
    target = {"origin_id": origin, "binding": BINDING, "due_ms": REQUEST["due_ms"]}
    assert apple.completion_target(tmp_path, origin) == target
    assert apple.completion_target(tmp_path, origin, title=REQUEST["title"]) == target
    for title in ("", REQUEST["title"] + " ", "other", 1):
        assert apple.completion_target(tmp_path, origin, title=title) is None
    for diff in ({"origin_id": origin[:31]}, {"request_id": origin}, {"binding": "d" * 32}):
        assert apple.complete_reminder(tmp_path, **{**COMPLETE, **diff})["status"] == "invalid"
    clock[0] = REQUEST["due_ms"] + 60_000
    now = datetime.fromtimestamp(clock[0] / 1000, UTC).isoformat()
    poll = apple.open_poll(tmp_path, report(checked_at=now))
    other = {**COMPLETE, "request_id": "f" * 32}
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda r: apple.complete_reminder(tmp_path, **r), [COMPLETE, other]))
    assert sorted(o["status"] for o in outcomes) == ["conflict", "pending"]
    assert apple.completion_target(tmp_path, origin) is None
    item = apple.claim(tmp_path, poll)
    approved = {**COMPLETE, "request_id": item["request_id"]}
    assert item == {
        **approved,
        "title": "",
        "op": "complete",
        "due_ms": REQUEST["due_ms"],
        "delivery": item["delivery"],
        "expires_ms": clock[0] + apple.DELIVERY_MS,
    }
    assert not apple.receipt(tmp_path, item["delivery"], "created")
    assert apple.receipt(tmp_path, item["delivery"], "completed")
    assert apple.receipt(tmp_path, item["delivery"], "completed")
    result = apple.reminder_status(tmp_path, approved["request_id"])
    assert result["completed"] and not result["created"]
    assert apple.complete_reminder(tmp_path, **approved) == result
    assert apple.completion_target(tmp_path, origin) is None
    assert check(tmp_path)["status"] == "created"
    poll = apple.open_poll(tmp_path, report(checked_at=now))
    retry = {**COMPLETE, "request_id": "e" * 32}
    assert apple.complete_reminder(tmp_path, **retry)["status"] == "conflict"
    assert not apple.claim(tmp_path, poll)
    assert REQUEST["title"].encode() not in apple._path(tmp_path).read_bytes()


@pytest.mark.parametrize("end", ["timeout", "unknown", "failed", "expired", "unclaimed"])
def test_completion_no_automatic_retry_and_lost_receipt(tmp_path, clock, end):
    _create(tmp_path)
    poll = apple.open_poll(tmp_path, report())
    assert apple.complete_reminder(tmp_path, **COMPLETE)["status"] == "pending"
    if end == "unclaimed":
        apple.close_poll(tmp_path, poll)
    else:
        item = apple.claim(tmp_path, poll)
        if end == "timeout":
            clock[0] += apple.DELIVERY_MS + apple.RECEIPT_MS
        else:
            assert apple.receipt(tmp_path, item["delivery"], end)
    poll = apple.open_poll(tmp_path, report())
    again = apple.complete_reminder(tmp_path, **COMPLETE)
    assert again["status"] == {"unclaimed": "expired", "timeout": "unknown"}.get(end, end)
    assert not apple.claim(tmp_path, poll)
    blocked = end in ("timeout", "unknown")
    assert bool(apple.completion_target(tmp_path, COMPLETE["origin_id"])) != blocked
    retry = {**COMPLETE, "request_id": "e" * 32}
    assert apple.complete_reminder(tmp_path, **retry)["status"] == ("conflict" if blocked else "pending")
    if end == "timeout":
        assert apple.receipt(tmp_path, item["delivery"], "completed")
        assert apple.reminder_status(tmp_path, COMPLETE["request_id"])["completed"]
        assert not apple.claim(tmp_path, poll)


def test_completion_cannot_follow_rebound_list(tmp_path, clock):
    _create(tmp_path)
    poll = apple.open_poll(tmp_path, report(binding="d" * 32))
    assert apple.complete_reminder(tmp_path, **COMPLETE)["status"] == "unavailable"
    assert not apple.claim(tmp_path, poll)
    poll = apple.open_poll(tmp_path, report())
    assert apple.complete_reminder(tmp_path, **COMPLETE)["status"] == "unavailable"
    assert not apple.claim(tmp_path, poll)


def test_migrate_old_default_list_receipt_without_retargeting(tmp_path, clock):
    path = apple._path(tmp_path)
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
          CREATE TABLE live(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                            poll TEXT NOT NULL, until_ms INTEGER NOT NULL);
          CREATE TABLE requests(
            request_id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, poll TEXT,
            title TEXT, due_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
            updated_ms INTEGER NOT NULL, status TEXT NOT NULL, delivery TEXT UNIQUE,
            CHECK((status='pending')=(title IS NOT NULL)));
          CREATE UNIQUE INDEX active_poll ON requests(poll) WHERE status='pending';
        """)
        db.execute("INSERT INTO live VALUES(1,'old',?)", (NOW + 10000,))
        db.executemany(
            "INSERT INTO requests VALUES(?,X'00','old',?,?,?,?,?,NULL)",
            [
                (COMPLETE["origin_id"], None, NOW, NOW, NOW, "created"),
                ("d" * 32, "legacy", NOW + 1000, NOW + 1000, NOW, "pending"),
            ],
        )
    assert check(tmp_path)["created"]
    assert apple.completion_target(tmp_path, COMPLETE["origin_id"]) is None
    poll = apple.open_poll(tmp_path, report())
    assert apple.reminder_status(tmp_path, "d" * 32)["status"] == "expired"
    assert check(tmp_path)["created"]
    assert apple.completion_target(tmp_path, COMPLETE["origin_id"]) is None
    assert apple.complete_reminder(tmp_path, **COMPLETE)["status"] == "invalid"
    assert not apple.claim(tmp_path, poll)
    assert apple.create_reminder(tmp_path, **{**REQUEST, "request_id": "e" * 32})["status"] == "pending"


def test_loopback_tls_poll_receipt_and_legacy_preview(tmp_path):
    """Local disposable TLS server; no user settings, archive or Apple account."""
    cert, key = tmp_path / "test.pem", tmp_path / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    client = ssl.create_default_context(cafile=str(cert))
    with bridge.PrivatePreview(("127.0.0.1", 0), bridge.Handler) as server:
        server.peer = "127.0.0.1"
        server.auth = b"Bearer synthetic"
        server.data = tmp_path
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, **headers):
            with closing(HTTPSConnection(*server.server_address, context=client, timeout=5)) as conn:
                conn.request(
                    "GET" if path == "/v1/preview" else "POST",
                    path,
                    headers={
                        "Authorization": "Bearer synthetic",
                        "X-EventKit-Version": apple.VERSION,
                        **headers,
                    },
                )
                response = conn.getresponse()
                return response.status, response.read()

        h = {
            "X-EventKit-Access": "full",
            "X-EventKit-Lists": "2",
            "X-EventKit-Writable": "1",
            "X-EventKit-iCloud": "1",
            "X-EventKit-Social": BINDING,
        }
        try:
            assert request("/v2/poll", **{**h, "Authorization": "Bearer invalid"})[0] == 403
            assert request("/v2/create", **h)[0] == 403
            assert request("/v2/poll", **{**h, "X-EventKit-Version": "0.1.0"})[0] == 403
            assert request("/v2/poll", **{**h, "X-EventKit-Version": "0.2.0"})[0] == 403
            assert request("/v2/poll", **{**h, "X-EventKit-Default": "1"})[0] == 400
            assert request("/v2/poll", **{**h, "X-EventKit-Writable": "0"})[0] == 400
            for bad in ("", "bad", "1", "F" * 32, BINDING + "0"):
                assert request("/v2/poll", **{**h, "X-EventKit-Social": bad})[0] == 400
            code, body = request("/v2/poll", **{**h, "X-EventKit-Social": "none"})
            assert code == 200 and "action" not in json.loads(body)
            assert apple.apple_status(tmp_path)["reason"] == "no_writable_social"
            code, body = request("/v1/preview", **h)
            assert code == 200 and "action" not in json.loads(body)
            assert not apple.apple_status(tmp_path)["write_enabled"]
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(request, "/v2/poll", **h)
                for _ in range(150):
                    if apple.apple_status(tmp_path)["ready"]:
                        break
                    time.sleep(0.01)
                job = {**REQUEST, "due_ms": apple._now() + 60000}
                assert apple.create_reminder(tmp_path, **job)["status"] == "pending"
                code, body = pending.result()
            item = json.loads(body)["action"]
            assert code == 200 and item["title"] == REQUEST["title"]
            assert check(tmp_path)["status"] == "dispatched"
            headers = {"X-EventKit-Delivery": item["delivery"], "X-EventKit-Result": "created"}
            assert request("/v2/receipt", **{**headers, "Authorization": "invalid"})[0] == 403
            assert request("/v2/receipt", **headers)[0] == 200
            assert check(tmp_path)["status"] == "created"
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(request, "/v2/poll", **h)
                for _ in range(150):
                    if apple.apple_status(tmp_path)["ready"]:
                        break
                    time.sleep(0.01)
                assert apple.complete_reminder(tmp_path, **COMPLETE)["status"] == "pending"
                code, body = pending.result()
            item = json.loads(body)["action"]
            assert code == 200 and item["op"] == "complete"
            assert item["binding"] == BINDING and item["origin_id"] == REQUEST["request_id"]
            headers = {"X-EventKit-Delivery": item["delivery"], "X-EventKit-Result": "completed"}
            assert request("/v2/receipt", **headers)[0] == 200
            assert apple.reminder_status(tmp_path, COMPLETE["request_id"])["completed"]
            assert not (tmp_path / "archive.sqlite3").exists()
            assert REQUEST["title"] not in (tmp_path / "eventkit/status.json").read_text()
        finally:
            server.shutdown()
            thread.join()
