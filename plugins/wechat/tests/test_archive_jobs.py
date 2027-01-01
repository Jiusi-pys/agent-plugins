import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from beeper_personal.archive import Archive
from beeper_personal.archive_jobs import FULL_SCOPE, archive_job, readonly, run_archive_job
from beeper_personal.beeper import BeeperError


class History:
    def __init__(self, network="WeChat"):
        self.network = network
        self.pages = {
            None: (["new", "boundary"], "older"),
            "older": (["old"], "oldest"),
            "oldest": (["oldest"], None),
        }
        self.timestamps = {
            "new": "2027-01-01T00:00:00+08:00",
            "boundary": "2026-12-25T00:00:00+08:00",
            "old": "2026-12-24T23:59:59+08:00",
            "oldest": "2020-01-01T00:00:00+08:00",
        }
        self.calls = []
        self.failure = None

    def accounts(self):
        return [{"accountID": "a", "network": self.network, "status": "connected"}]

    def chat_page(self, aid, cursor):
        return [{"accountID": aid, "network": self.network, "id": "c"}], None

    def message_page(self, cid, cursor):
        self.calls.append(cursor)
        if cursor == self.failure == "older":
            raise BeeperError("Fixture history failure")
        ids, older = self.pages[cursor]
        records = [
            {"accountID": "a", "chatID": cid, "id": mid, "timestamp": self.timestamps[mid]}
            for mid in ids
        ]
        return records, older


@pytest.mark.parametrize("network", ["WeChat", "Beeper"])
def test_full_backup_restore_and_retry_preserves_previous(tmp_path, monkeypatch, network):
    boundary = datetime.fromisoformat(History().timestamps["boundary"]).timestamp()
    monkeypatch.setattr("beeper_personal.archive_jobs.recent_cutoff", lambda _: int(boundary * 1000))
    path = tmp_path / "archive.sqlite3"
    api = History(network)
    first = run_archive_job(api, path, full=True)
    assert api.calls == [None, "older", "oldest", None, "older"]
    backup_dir = tmp_path / "backups"
    previous = backup_dir / first["backup"]
    assert first["restore_verified"] and first["archived_visible_messages"] == {network: 4}
    original_digest = hashlib.sha256(previous.read_bytes()).digest()
    assert previous.stat().st_mode & 0o777 == 0o600
    with closing(readonly(previous)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (4,)
        assert db.execute("SELECT 1 FROM meta WHERE key=?", (FULL_SCOPE,)).fetchone() is None
    api.failure = "older"
    api.calls.clear()
    with pytest.raises(BeeperError, match="Fixture history failure"):
        run_archive_job(api, path, full=True)
    assert api.calls == [None, "older"]
    assert list(backup_dir.iterdir()) == [previous]
    assert hashlib.sha256(previous.read_bytes()).digest() == original_digest
    api.calls.clear()
    api.failure = None
    resumed = run_archive_job(api, path, full=True)
    assert resumed["restore_verified"] and api.calls == ["older", "oldest", None, "older"]
    assert previous.is_file() and (backup_dir / resumed["backup"]).is_file()


def test_append_stops_at_seven_day_window_and_does_not_mark_a_full_scan(tmp_path):
    path = tmp_path / "archive.sqlite3"
    api = History()
    clock = datetime.fromisoformat("2027-01-01T13:30:00+08:00").timestamp
    with closing(Archive(path, clock)) as store:
        outcome = archive_job(store, api, path, full=False)
        stored = [row[0] for row in store.db.execute("SELECT id FROM messages ORDER BY id")]
        assert stored == ["boundary", "new"]
        assert not store.chat(("a", "c"))["backfilled"]
    assert api.calls == [None, "older"]
    assert outcome["mode"] == "append"
    assert not (tmp_path / "backups").exists()


def test_invalid_restore_never_publishes_a_snapshot(tmp_path, monkeypatch):
    from beeper_personal import archive_jobs

    api = History()
    actual_readonly = archive_jobs.readonly

    def broken_restore(path):
        if path.name == "restore-check.sqlite3":
            raise sqlite3.DatabaseError("fixture damaged restore")
        return actual_readonly(path)

    monkeypatch.setattr(archive_jobs, "readonly", broken_restore)
    with pytest.raises(sqlite3.DatabaseError):
        run_archive_job(api, tmp_path / "archive.sqlite3", full=True)
    assert list((tmp_path / "backups").iterdir()) == []
