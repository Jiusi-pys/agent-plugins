"""Manual task corrections use only synthetic messages, timers and simulation links."""

from datetime import datetime

import pytest

from beeper_personal.archive import Archive
from beeper_personal.followup_store import change, detail, page
from beeper_personal.followups import tick

T = int(datetime.fromisoformat("2031-03-01T11:00:00+08:00").timestamp() * 1000)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr("beeper_personal.followup_store.milliseconds", lambda: T)
    archive = Archive(tmp_path / "synthetic.db")
    db = archive.db
    db.executescript("""
        INSERT INTO accounts(account_id,network) VALUES ('wx','WeChat'),('alt','WeChat');
        INSERT INTO chats(account_id,id,kind) VALUES
           ('wx','c','single'),('wx','d','single'),('alt','c','single');
        INSERT INTO people(person_id,alias) VALUES ('p','demo'),('q','other');
        INSERT INTO identities(account_id,sender_id,person_id,enabled_since_ms)
          VALUES ('wx','friend','p',2),('alt','friend','p',2),('wx','other','q',2);
        INSERT INTO person_tags VALUES ('p','classmate',1),('q','classmate',1);
    """)
    with db:
        for n in range(1, 7):
            db.execute(
                "INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)"
                " VALUES('wx','c',?,1,'fixture','friend',?,'TEXT',?)",
                (str(n), int(n == 6), "fixture" + str(n)),
            )
    try:
        yield db
        assert not db.in_transaction
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        archive.close()


def manual(db, mid, due=1000, kind="task"):
    return change(
        db, {"op": "manual", "kind": kind, "msg_pk": mid, "person_id": "p", "due_ms": T + due}
    )["followup_id"]


def merge(db, fid, oid, rev=1, other_rev=1):
    return change(
        db,
        {
            "op": "merge",
            "followup_id": fid,
            "revision": rev,
            "other_id": oid,
            "other_revision": other_rev,
        },
    )["followup_id"]


def split(db, fid, rev, mid):
    return change(db, {"op": "split", "followup_id": fid, "revision": rev, "msg_pk": mid})["followup_id"]


def links(db, fid):
    return {(m["msg_pk"], m["role"]) for m in detail(db, fid)["messages"]}


def test_merge_keeps_deadline_sources_and_audit_without_duplicate_reminder(db):
    keep = manual(db, 1, due=1000)
    old = manual(db, 2, due=2000)
    with db:
        db.executemany(
            "INSERT INTO followup_messages VALUES(?,?,?)",
            [(keep, 2, "evidence"), (old, 3, "evidence"), (old, 6, "reply")],
        )
        assert tick(db, T + 2500) == 2
    candidates = detail(db, keep)["merge_candidates"]
    assert len(candidates) == 1 and candidates[0]["followup_id"] == old
    assert candidates[0]["revision"] == 1 and candidates[0]["title"]
    assert merge(db, keep, old) == keep
    assert links(db, keep) == {(1, "source"), (2, "source"), (3, "evidence"), (6, "reply")}
    assert links(db, old) == {(2, "source"), (3, "evidence"), (6, "reply")}
    assert detail(db, keep)["item"]["due_ms"] == T + 1000
    assert detail(db, old)["item"]["merged"] is True
    assert page(db, "history")["items"][0]["merged"] is True
    assert detail(db, old)["history"][0]["reason_code"] == "merged"
    assert detail(db, keep)["history"][0]["reason_code"] == "merge"
    with pytest.raises(ValueError):
        change(db, {"op": "reopen", "followup_id": old, "revision": 2})
    with db:
        assert tick(db, T + 3000) == 0
    assert dict(db.execute("SELECT followup_id,sync_state FROM reminder_links")) == {
        keep: "simulated",
        old: "cancelled",
    }
    assert db.execute("SELECT count(*) FROM action_runs").fetchone()[0] == 2


def test_multiple_splits_require_confirmation_and_maintain_one_reply(db):
    reply = manual(db, 1, due=30000, kind="reply")
    keep = manual(db, 1)
    old = manual(db, 2)
    other = manual(db, 3)
    merge(db, keep, old)
    merge(db, keep, other, rev=2)
    a = split(db, keep, 3, 1)
    b = split(db, keep, 4, 2)
    assert links(db, keep) == {(3, "source")}
    assert links(db, a) == {(1, "source")}
    assert links(db, b) == {(2, "source")}
    assert links(db, reply) == {(1, "source")}
    assert detail(db, reply)["merge_candidates"] == []
    for fid in (a, b):
        row = detail(db, fid)
        assert row["item"]["stage"] == "review" and row["item"]["wake_ms"] is None
        assert row["history"][0]["reason_code"] == "split_from"
    assert not db.execute("SELECT 1 FROM timer_jobs WHERE followup_id IN (?,?)", (a, b)).fetchone()
    with db:
        assert tick(db, T + 1000) == 1
    change(db, {"op": "accept", "followup_id": a, "revision": 1, "due_ms": T + 2000})
    with db:
        assert tick(db, T + 2000) == 1
    assert set(dict(db.execute("SELECT followup_id,sync_state FROM reminder_links"))) == {keep, a}
    assert db.execute("SELECT count(*) FROM followups WHERE kind='reply'").fetchone()[0] == 1
    with pytest.raises(ValueError):
        split(db, keep, 5, 3)
    with pytest.raises(ValueError):
        split(db, reply, 1, 1)


@pytest.mark.parametrize(
    "column,value",
    [
        ("chat_id", "d"),
        ("account_id", "alt"),
        ("person_id", "q"),
        ("event_id", "material_request"),
        ("stage", "review"),
        ("kind", "reply"),
        ("state", "done"),
    ],
)
def test_reject_incompatible_actions(db, column, value):
    keep = manual(db, 1)
    old = manual(db, 2)
    with db:
        db.execute(f"UPDATE followups SET {column}=?, revision=2 WHERE followup_id=?", (value, old))
    assert detail(db, keep)["merge_candidates"] == []
    with pytest.raises(ValueError):
        merge(db, keep, old, other_rev=2)
    assert links(db, keep) == {(1, "source")}
    assert detail(db, keep)["item"]["revision"] == 1


def test_revision_guards_and_no_split_of_withdrawn_or_supporting_text(db):
    first = manual(db, 1)
    second = manual(db, 2)
    for args in ((first, first), (first, second, 2, 1), (first, second, 1, 2)):
        with pytest.raises(ValueError):
            merge(db, *args)
    merge(db, first, second)
    with pytest.raises(ValueError):
        split(db, first, 1, 1)
    with db:
        db.execute("INSERT INTO followup_messages VALUES(?,3,'evidence')", (first,))
    with pytest.raises(ValueError):
        split(db, first, 2, 3)
    with db:
        db.execute("UPDATE messages SET deleted=1, text=NULL WHERE msg_pk=2")
    for mid in (1, 2):
        with pytest.raises(ValueError):
            split(db, first, 2, mid)
    assert detail(db, first)["item"]["revision"] == 2
    assert page(db, "all")["total"] == 2
