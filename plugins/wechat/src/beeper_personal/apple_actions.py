"""One-shot EventKit handoff. Only the local, explicitly confirmed caller may submit.

The paired Mac may hold a poll open and acknowledge its delivery. It cannot
submit a request. A poll owns at most one item, never an offline backlog.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

VERSION = "0.2.0"
POLL_MS = 15_000
DELIVERY_MS = 10_000
RECEIPT_MS = 20_000
ID = re.compile("[0-9a-f]{32}")
RESULTS = ("created", "failed", "expired", "unknown")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS live (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  poll TEXT NOT NULL, until_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, poll TEXT,
  title TEXT, due_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
  updated_ms INTEGER NOT NULL, status TEXT NOT NULL, delivery TEXT UNIQUE,
  CHECK((status='pending')=(title IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS active_poll ON requests(poll) WHERE status='pending';
"""


def _now():
    return time.time_ns() // 1_000_000


def _path(data):
    return data / "eventkit" / "actions.sqlite3"


@contextmanager
def _db(data, *, write=False):
    path = _path(data)
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
    with closing(
        sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=2)
    ) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.execute("PRAGMA secure_delete=ON")
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
        with db:
            yield db


def _active(db, now):
    row = db.execute("SELECT poll,until_ms FROM live WHERE singleton=1").fetchone()
    return row if row and 0 < row["until_ms"] - now <= POLL_MS else None


def _status(data, db, now):
    out = {
        "ready": False,
        "write_enabled": False,
        "authorized": False,
        "fresh": False,
        "bridge_version": None,
        "checked_at": None,
        "checked_ms": None,
        "accessible_lists": 0,
        "writable_lists": 0,
        "icloud_lists": 0,
        "default_writable": False,
        "reason": "offline",
    }
    try:
        report = json.loads((data / "eventkit/status.json").read_text())
        stamp = datetime.fromisoformat(report["checked_at"])
        counts = {k: report[k] for k in ("accessible_lists", "writable_lists", "icloud_lists")}
        if (
            stamp.tzinfo is None
            or any(type(n) is not int or not 0 <= n <= 99999 for n in counts.values())
            or max(counts["writable_lists"], counts["icloud_lists"]) > counts["accessible_lists"]
        ):
            return out
        seen = int(stamp.timestamp() * 1000)
        version = report.get("bridge_version")
        out.update(
            counts,
            checked_at=stamp.isoformat(),
            checked_ms=seen,
            fresh=0 <= now - seen <= 360_000,
            authorized=report.get("authorization") == "full",
            default_writable=report.get("default_writable") is True,
            bridge_version=version if version in (VERSION, "0.1.0") else None,
        )
        if not out["fresh"]:
            return out
        if version != VERSION:
            out["reason"] = "upgrade_required"
        elif not out["authorized"]:
            out["reason"] = "unauthorized"
        elif not out["default_writable"] or counts["writable_lists"] == 0:
            out["reason"] = "no_writable_default"
        elif report.get("write_enabled") is True and db is not None and (live := _active(db, now)):
            busy = db.execute(
                "SELECT 1 FROM requests WHERE status='pending' AND poll=?", (live["poll"],)
            ).fetchone()
            if busy or live["until_ms"] - now < 500:
                out["reason"] = "busy"
            else:
                out.update(ready=True, write_enabled=True, reason=None)
    except (OSError, TypeError, KeyError, ValueError, OverflowError, RecursionError):
        pass
    return out


def apple_status(data: Path) -> dict:
    """A recent aggregate report alone never authorizes a write."""
    try:
        with _db(data) as db:
            return _status(data, db, _now())
    except (OSError, sqlite3.Error):
        return _status(data, None, _now())


def _valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _result(status, request_id=None, **fields):
    return {"request_id": request_id, "status": status, "created": status == "created", **fields}


def _lookup(db, request_id):
    return db.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()


def _project(row, now):
    state = row["status"]
    if state == "pending" and now >= row["expires_ms"]:
        state = "expired"
    if state == "dispatched" and now >= row["expires_ms"] + RECEIPT_MS:
        state = "unknown"
    return _result(
        state,
        row["request_id"],
        due_ms=row["due_ms"],
        expires_ms=row["expires_ms"],
        updated_ms=row["updated_ms"],
    )


def reminder_status(data: Path, request_id: str) -> dict:
    if not _valid_id(request_id):
        return _result("invalid")
    if not _path(data).exists():
        return _result("not_found", request_id)
    try:
        with _db(data) as db:
            row = _lookup(db, request_id)
            return _project(row, _now()) if row else _result("not_found", request_id)
    except (OSError, sqlite3.Error):
        return _result("unknown", request_id)


def create_reminder(data: Path, *, request_id: str, title: str, due_ms: int) -> dict:
    """Submit once AFTER confirmation of these exact arguments. No automatic retries."""
    if (
        not _valid_id(request_id)
        or type(due_ms) is not int
        or not 0 < due_ms < 253402300800000
        or not isinstance(title, str)
        or not 1 <= len(title) <= 200
        or not title.strip()
        or not title.isprintable()
    ):
        return _result("invalid")
    digest = hashlib.sha256(f"{due_ms}\n{title}".encode()).digest()
    try:
        with _db(data, write=True) as db:
            now = _now()
            existing = _lookup(db, request_id)
            if existing:
                if not hmac.compare_digest(digest, existing["fingerprint"]):
                    return _result("conflict", request_id)
                return _project(existing, now)
            info = _status(data, db, now)
            live = _active(db, now) if info["ready"] and due_ms > now else None
            state = "pending" if live else ("expired" if due_ms <= now else "unavailable")
            # Even a rejected request consumes its id. Restoring connectivity cannot enqueue it.
            db.execute(
                """INSERT INTO requests(request_id,fingerprint,poll,title,due_ms,expires_ms,updated_ms,status)
                          VALUES(?,?,?,?,?,?,?,?)""",
                (
                    request_id,
                    digest,
                    live["poll"] if live else None,
                    title if live else None,
                    due_ms,
                    min(due_ms, now + DELIVERY_MS) if live else now,
                    now,
                    state,
                ),
            )
            result = _project(_lookup(db, request_id), now)
            if state == "unavailable":
                result["reason"] = info["reason"]
            return result
    except (OSError, sqlite3.Error):
        return _result("unknown", request_id)


def _expire(db, poll, now):
    db.execute(
        "UPDATE requests SET status='expired',title=NULL,updated_ms=? WHERE status='pending' AND poll=?",
        (now, poll),
    )
    db.execute("DELETE FROM live WHERE poll=?", (poll,))


def open_poll(data, report):
    """Replace the previous poll atomically. Denials and v1 heartbeats revoke the slot."""
    with _db(data, write=True) as db:
        now = _now()
        prev = db.execute("SELECT poll FROM live").fetchone()
        if prev:
            _expire(db, prev["poll"], now)
        path = data / "eventkit/status.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(report))
        os.replace(temp, path)
        if (
            report.get("bridge_version") != VERSION
            or report.get("authorization") != "full"
            or report.get("write_enabled") is not True
            or report.get("default_writable") is not True
            or report.get("writable_lists", 0) < 1
        ):
            return None
        poll = secrets.token_hex(16)
        db.execute("INSERT INTO live VALUES(1,?,?)", (poll, now + POLL_MS))
        return poll


def close_poll(data, poll):
    with _db(data, write=True) as db:
        _expire(db, poll, _now())


def claim(data, poll):
    """Mark as dispatched BEFORE sending. A dropped response never returns to pending."""
    with _db(data) as db:
        if not db.execute(
            "SELECT 1 FROM requests WHERE poll=? AND status='pending'", (poll,)
        ).fetchone():
            return None
    with _db(data, write=True) as db:
        now = _now()
        live = _active(db, now)
        if not live or live["poll"] != poll:
            return None
        row = db.execute("SELECT * FROM requests WHERE poll=? AND status='pending'", (poll,)).fetchone()
        if not row:
            return None
        _expire(db, poll, now)
        if now >= row["expires_ms"]:
            return None
        delivery = secrets.token_hex(16)
        db.execute(
            """UPDATE requests SET status='dispatched',delivery=?,updated_ms=? WHERE request_id=?""",
            (delivery, now, row["request_id"]),
        )
        return {
            "request_id": row["request_id"],
            "delivery": delivery,
            "title": row["title"],
            "due_ms": row["due_ms"],
            "expires_ms": row["expires_ms"],
        }


def receipt(data, delivery, result):
    """Only a holder of this specific delivery can acknowledge it. No resubmission."""
    if not _valid_id(delivery) or result not in RESULTS:
        return False
    with _db(data, write=True) as db:
        row = db.execute("SELECT status FROM requests WHERE delivery=?", (delivery,)).fetchone()
        if not row or row["status"] != "dispatched":
            return bool(row and row["status"] == result)
        db.execute(
            "UPDATE requests SET status=?,updated_ms=? WHERE delivery=?", (result, _now(), delivery)
        )
        return True
