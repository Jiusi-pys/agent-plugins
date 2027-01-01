import json
from dataclasses import dataclass
from datetime import datetime

import pytest

from beeper_personal.archive import Archive
from beeper_personal.archive_api import PageNotReady
from beeper_personal.beeper import BeeperError, Unavailable
from beeper_personal.sync import Sync

KEY = ("wx", "c")
STAMP = "2026-12-31T12:00:00.000Z"


def msg(i, **extra):
    return {
        "id": str(i),
        "chatID": "c",
        "accountID": "wx",
        "text": str(i),
        "timestamp": STAMP,
        "type": "TEXT",
        **extra,
    }


@dataclass
class Fake:
    pages: dict
    latest: str = STAMP

    def accounts(self):
        return [{"accountID": "wx", "network": "WeChat"}, {"accountID": "x", "network": "Other"}]

    def chat_page(self, aid, cursor=None):
        assert aid == "wx"
        return [
            {
                "id": "c",
                "accountID": aid,
                "network": "WeChat",
                "isArchived": True,
                "lastActivity": self.latest,
            }
        ], None

    def message_page(self, cid, cursor):
        result = self.pages[cursor]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def ctx(tmp_path):
    clock = [int(datetime.fromisoformat(STAMP).timestamp()) + 60]
    api = Fake({None: ([msg(3), msg(2)], "a"), "a": ([msg(2), msg(1)], None)})
    a = Archive(tmp_path / "archive.db", lambda: clock[0])
    sync = Sync(a, api, {"WeChat"})
    yield a, sync, api, clock
    a.close()


def drain(sync):
    for _ in range(50):
        if not sync.step():
            return
    pytest.fail("pagination did not finish")


def read(a):
    return {r["id"]: r["text"] for r in a.db.execute("select * from messages where deleted=0")}


def test_restart_during_initial_recent_scan_and_catchup(ctx):
    a, s, api, clock = ctx
    assert s.step() and a.chat(KEY)["catchup"] == "a"
    assert a.chat(KEY)["archived"]
    drain(Sync(a, api, {"WeChat"}))
    assert a.chat(KEY)["head"] == "3" and len(read(a)) == 3
    assert not a.chat(KEY)["backfilled"]
    api.pages = {
        None: ([msg(7), msg(6)], "b"),
        "b": ([msg(5), msg(4)], "c"),
        "c": ([msg(3), msg(2)], "a"),
    }
    clock[0] += 301
    assert s.step() and a.chat(KEY)["head"] == "3"
    assert a.chat(KEY)["catchup"] == "b"
    resumed = Sync(a, api, {"WeChat"})
    drain(resumed)
    assert a.chat(KEY)["head"] == "7" and len(read(a)) == 7
    assert not a.chat(KEY)["catchup"]
    assert a.db.execute("SELECT count(*) FROM cursors").fetchone()[0] == 0


def test_new_message_while_catching_up(ctx):
    a, s, api, clock = ctx
    drain(s)
    api.pages[None] = ([msg(5), msg(4)], "gap")
    api.pages["gap"] = ([msg(3), msg(2)], "older")
    clock[0] += 305
    s.step()
    api.pages[None] = ([msg(6), msg(5)], "gap")
    s.event({"type": "message.upserted", "chatID": "c", "ids": ["6"]})
    drain(s)
    assert a.chat(KEY)["head"] == "6" and len(read(a)) == 6


def test_removed_account_preserves_history(ctx, monkeypatch):
    a, s, api, clock = ctx
    drain(s)
    monkeypatch.setattr(api, "accounts", list)
    clock[0] += 65
    drain(s)
    assert a.db.execute("SELECT error FROM accounts").fetchone()[0] == "offline"
    assert len(read(a)) == 3


def test_atomic_and_cycle(ctx):
    a, s, api, clock = ctx
    api.pages["a"] = ([msg(1), msg(0, accountID="bad")], None)
    drain(s)
    assert len(read(a)) == 2 and a.chat(KEY)["catchup"] == "a" and a.chat(KEY)["error"]
    api.pages["a"] = ([msg(1)], "b")
    api.pages["b"] = ([msg(0)], "a")
    clock[0] += 70
    drain(s)
    assert "0" not in read(a)
    assert a.chat(KEY)["catchup"] is None and a.chat(KEY)["error"]
    api.pages["a"] = ([msg(1), msg(0)], None)
    clock[0] += 70
    drain(s)
    assert a.chat(KEY)["head"] == "3" and len(read(a)) == 4


def test_hidden_delete_and_stale_replay(ctx):
    a, s, api, _ = ctx
    s.event({"type": "message.deleted", "chatID": "c", "ids": ["1"]})
    drain(s)
    assert "1" not in read(a)
    a.upsert(KEY, [msg(2, isHidden=True)])
    assert "2" not in read(a)
    a.upsert(KEY, [msg(2), msg(1)])
    assert read(a) == {"2": "2", "3": "3"}
    other = Sync(a, api, {"WeChat"})
    other.event({"type": "message.deleted", "chatID": "c", "ids": ["2"]})
    drain(other)
    assert read(a) == {"3": "3"}
    assert (
        a.db.execute("select count(*) from messages where deleted=1 and text is not null").fetchone()[0]
        == 0
    )


def test_events_edit_and_new(ctx):
    a, s, api, _clock = ctx
    drain(s)
    api.lookup = lambda cid, mid: msg(mid, text="changed", editedTimestamp="2027-01-01T00:00:00Z")
    api.pages[None] = ([msg(4), msg(3)], "a")
    s.event(
        {"type": "message.upserted", "chatID": "c", "ids": ["1", "4"], "entries": [msg(1, text=None)]}
    )
    drain(s)
    assert read(a)["1"] == "changed" and read(a)["4"] == "4"
    a.upsert(KEY, [msg(1)])
    assert read(a)["1"] == "changed"
    api.pages[None] = ([msg(5), msg(4)], "new")
    s.event({"type": "offline"})
    s.event({"type": "subscriptions.updated"})
    drain(s)
    assert read(a)["5"] == "5"
    assert len(read(a)) == 5


def test_partial_api_page_keeps_checkpoint(ctx):
    a, s, api, clock = ctx
    api.pages["a"] = PageNotReady()
    drain(s)
    assert a.chat(KEY)["catchup"] == "a" and not a.chat(KEY)["head"]
    api.pages["a"] = ([msg(1)], None)
    clock[0] += 2
    drain(s)
    assert a.chat(KEY)["head"] == "3" and len(read(a)) == 3


def test_recent_scan_skips_older_history(ctx):
    a, s, api, _ = ctx
    old = "2026-01-01T00:00:00Z"
    api.pages[None] = ([msg(3), msg(2, timestamp=old)], "a")
    api.pages["a"] = ([msg(1, timestamp=old)], "never-read")
    drain(s)
    assert read(a) == {"3": "3"}
    assert a.chat(KEY)["head"] == "3" and a.chat(KEY)["older"] is None


def test_attachments(ctx):
    a, s, _, _ = ctx
    drain(s)
    a.upsert(
        KEY, [msg(3, attachments=[{"fileName": "a", "srcURL": "secret", "id": "abc", "other": "extra"}])]
    )
    data = a.db.execute("SELECT attachments FROM messages WHERE id='3'").fetchone()[0]
    assert json.loads(data) == [{"fileName": "a", "id": "abc"}]


def test_network_gate_and_recovery(ctx):
    a, s, api, clock = ctx
    drain(Sync(a, api, {"Other"}))
    assert not read(a)
    api.pages[None] = Unavailable("offline")
    drain(s)
    assert not read(a)
    clock[0] += 75
    api.pages[None] = ([msg(1)], None)
    drain(s)
    assert read(a) == {"1": "1"}
    with pytest.raises(BeeperError):
        a.upsert(KEY, [msg(2, chatID="bad")])
