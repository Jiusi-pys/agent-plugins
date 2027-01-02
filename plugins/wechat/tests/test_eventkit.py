"""Synthetic, disposable EventKit preview checks. Do not contact the paired Mac."""

import importlib.util
import json
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from beeper_personal.archive import Archive
from beeper_personal.dashboard import eventkit_status

spec = importlib.util.spec_from_file_location(
    "ek_preview", Path(__file__).resolve().parents[1] / "bridge/eventkit/preview.py"
)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def headers():
    return {
        "X-EventKit-Access": "full",
        "X-EventKit-Lists": "3",
        "X-EventKit-Writable": "2",
        "X-EventKit-iCloud": "1",
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("Access", "denied"),
        ("Access", "invalid"),
        ("Writable", "4"),
        ("Lists", "-2"),
        ("iCloud", "100000"),
        ("iCloud", "4"),
    ],
)
def test_reject_stale_or_invalid_client_metadata(key, value):
    with pytest.raises(ValueError):
        bridge.validate({**headers(), "X-EventKit-" + key: value})


def test_status_projection_sanitizes_and_expires(tmp_path):
    assert eventkit_status(tmp_path) is None
    status = tmp_path / "eventkit/status.json"
    status.parent.mkdir()
    report = bridge.validate(headers())
    status.write_text(json.dumps({**report, "secret": "must-not-be-shared"}))
    state = eventkit_status(tmp_path)
    assert state["fresh"] and state["authorized"] and not state["write_enabled"]
    assert state["icloud_lists"] == 1 and "secret" not in state
    report["checked_at"] = datetime.fromtimestamp(time.time() - 370, UTC).isoformat()
    status.write_text(json.dumps(report))
    assert not eventkit_status(tmp_path)["fresh"]
    status.write_text("bad")
    assert eventkit_status(tmp_path) is None


def test_preview_contains_only_current_eligible_counts(tmp_path):
    path = tmp_path / "archive.sqlite3"
    now = 1000
    with closing(Archive(path)) as store:
        db = store.db
        db.executescript("""
          INSERT INTO meta VALUES('ws','online'),('heartbeat','1000');
          INSERT INTO accounts(account_id,network) VALUES('a','WeChat');
          INSERT INTO chats(account_id,id,kind) VALUES('a','d','single');
          INSERT INTO people(person_id,alias) VALUES('p','PRIVATE');
          INSERT INTO person_tags VALUES('p','family',0);
          INSERT INTO followups(account_id,chat_id,person_id,origin_key,event_id,kind,opened_ms)
             VALUES('a','d','p','test','reply_needed','reply',1);
          INSERT INTO reminder_links(followup_id,sync_key,synced_revision,updated_ms)
             VALUES(1,'private',1,1);
        """)
        assert bridge.preview(path, now) == {
            "mode": "local_simulation",
            "ready": True,
            "reply": 1,
            "task": 0,
        }
        assert not bridge.preview(path, now + 120)["ready"]
        with db:
            db.execute("update people set muted=1")
        assert bridge.preview(path, now)["reply"] == 0
        with db:
            db.execute("update people set muted=0")
            db.execute("update followups set revision=2")
        assert bridge.preview(path, now)["reply"] == 0
        assert db.execute("select synced_revision from reminder_links").fetchone()[0] == 1
