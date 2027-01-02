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
REQUEST = {"request_id": "a" * 32, "title": "仅用于模拟的标题", "due_ms": NOW + 3600000}


def report(**fields):
    return {
        "bridge_version": apple.VERSION,
        "checked_at": datetime.fromtimestamp(NOW / 1000, UTC).isoformat(),
        "authorization": "full",
        "accessible_lists": 3,
        "writable_lists": 2,
        "icloud_lists": 1,
        "default_writable": True,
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
        ({"authorization": "denied", "write_enabled": False}, "unauthorized"),
        ({"default_writable": False}, "no_writable_default"),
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
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "unavailable"
    next_poll = apple.open_poll(tmp_path, report())
    assert apple.create_reminder(tmp_path, **REQUEST)["status"] == "unavailable"
    assert apple.claim(tmp_path, next_poll) is None
    assert REQUEST["title"].encode() not in apple._path(tmp_path).read_bytes()


def test_lost_response_no_replay_and_late_receipt(tmp_path, clock):
    poll = apple.open_poll(tmp_path, report())
    assert apple.apple_status(tmp_path)["ready"]
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: apple.create_reminder(tmp_path, **REQUEST), range(5)))
    assert {r["status"] for r in results} == {"pending"}
    assert not any(r["created"] for r in results)
    assert not apple.apple_status(tmp_path)["ready"]
    assert apple.create_reminder(tmp_path, **{**REQUEST, "title": "other"})["status"] == "conflict"
    with ThreadPoolExecutor(max_workers=4) as pool:
        deliveries = list(filter(None, pool.map(lambda _: apple.claim(tmp_path, poll), range(4))))
    assert len(deliveries) == 1
    item = deliveries[0]
    assert {k: item[k] for k in REQUEST} == REQUEST
    assert check(tmp_path)["status"] == "dispatched"
    assert "delivery" not in check(tmp_path) and "title" not in check(tmp_path)
    assert not apple.receipt(tmp_path, item["request_id"], "created")
    assert not apple.receipt(tmp_path, item["delivery"], "other")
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
        {"request_id": "invalid"},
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
            "X-EventKit-Default": "1",
        }
        try:
            assert request("/v2/poll", **{**h, "Authorization": "Bearer invalid"})[0] == 403
            assert request("/v2/create", **h)[0] == 403
            assert request("/v2/poll", **{**h, "X-EventKit-Version": "0.1.0"})[0] == 403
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
            assert not (tmp_path / "archive.sqlite3").exists()
            assert REQUEST["title"] not in (tmp_path / "eventkit/status.json").read_text()
        finally:
            server.shutdown()
            thread.join()
