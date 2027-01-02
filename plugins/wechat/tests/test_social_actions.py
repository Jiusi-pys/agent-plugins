"""Synthetic archive, clock and transport only. No real messages or credentials."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime

import pytest

from beeper_personal import social_actions as social
from beeper_personal.archive import Archive
from beeper_personal.beeper import BeeperError
from beeper_personal.queue import Queue

NET = {"WeChat"}
START = 1_920_000_000_000
SEND = {"op": "send", "person_id": "p", "text": "固定正文\n第二行"}
SCHEDULE = {**SEND, "op": "schedule", "due_ms": START + 10_010}
AUTO = {**SEND, "op": "auto_reply", "due_ms": START + 30_000, "keyword": "你好"}


class Fixture:
    def __init__(self, data, db):
        self.data = data
        self.db = db
        self.now = START
        self.q = Queue(data / "outbox.sqlite3", lambda: self.now / 1000)
        self.q.claim()
        self.chat = {
            "id": "c",
            "accountID": "wx",
            "title": "小林",
            "network": "WeChat",
            "type": "single",
            "isReadOnly": False,
        }
        self.posts = []
        self.messages = {}

    def resolve(self, aid, cid):
        assert (aid, cid) == ("wx", "c")
        return self.chat

    def _request(self, path, *, pending):
        assert pending and path.startswith("chats/c/messages/")
        return self.messages.get(path.rsplit("/", 1)[-1])

    def send(self, chat, text):
        self.posts.append((chat, text))
        return "pending"

    def confirm(self, chat, pending):
        assert (chat, pending) == ("c", "pending")
        return "delivered"

    def approve(self, payload, key="one"):
        return social.social_execute(self.data, key, payload, social.social_preview(self.data, payload))

    def tick(self):
        return social.social_tick(self.data)

    def status(self):
        return social.social_status(self.data)

    def incoming(
        self,
        mid,
        *,
        ts=None,
        source="live",
        state="done",
        sender="friend",
        own=False,
        text="你好，最近如何？",
        kind="TEXT",
        deleted=0,
        edit=None,
    ):
        from beeper_personal.followup_rules import intake_mode

        ts = self.now if ts is None else ts
        stamp = datetime.fromtimestamp(ts / 1000, UTC).isoformat()
        self.messages[mid] = {
            "id": mid,
            "chatID": "c",
            "accountID": "wx",
            "isSender": own,
            "senderID": sender,
            "type": kind,
            "timestamp": stamp,
            "text": text,
        }
        with self.db:
            pk = self.db.execute(
                """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,
                kind,text,deleted,edited_at) VALUES('wx','c',?,?,?,?,?,?,?,?,?)""",
                (mid, ts, stamp, sender, own, kind, text, deleted, edit),
            ).lastrowid
            self.db.execute(
                """INSERT INTO message_work(msg_pk,change_key,source,enqueued_ms,state,received_mode)
                VALUES(?,'initial',?,?,?,?)""",
                (pk, source, self.now, state, intake_mode(self.db, "p")),
            )


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    with closing(Archive(tmp_path / "archive.sqlite3")) as store:
        db = store.db
        db.executescript("""
            INSERT INTO accounts(account_id,network) VALUES('wx','WeChat');
            INSERT INTO chats(account_id,id,title,kind) VALUES('wx','c','小林','single');
            INSERT INTO people(person_id,alias) VALUES('p','阿林');
            INSERT INTO identities(account_id,sender_id,person_id) VALUES('wx','friend','p');
            INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind,text)
            VALUES('wx','c','seed',1,'fixture','friend',0,'TEXT','private history');
            """)
        context = Fixture(tmp_path, db)
        monkeypatch.setattr(social, "_now", lambda: context.now)
        yield context


def test_preview_receipts_and_authorized_one_shot(ctx):
    p = social.social_preview(ctx.data, SEND)
    assert (p["account"], p["alias"], p["title"], p["chat_id"]) == ("wx", "阿林", "小林", "c")
    assert p["text"] == SEND["text"] and p["timezone"] == "Asia/Shanghai"
    assert not ctx.q.jobs() and not ctx.status()["rules"]
    with pytest.raises(ValueError):
        social.social_execute(ctx.data, "approval", {**SEND, "text": "changed"}, p)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: social.social_execute(ctx.data, "approval", SEND, p), range(6))
        )
    assert len({r["job_id"] for r in results}) == 1 and len(ctx.q.jobs()) == 1
    with pytest.raises(ValueError):
        ctx.approve(SCHEDULE, "approval")
    with ctx.q.db() as db:
        assert not db.execute("SELECT * FROM drafts").fetchall()
    with pytest.raises(ValueError):
        ctx.q.confirm(results[0]["job_id"])
    with pytest.raises(ValueError):
        ctx.q.preview(ctx.chat, "changed", edit=ctx.q.jobs()[0])
    assert not ctx.posts and not ctx.status()["jobs"][0]["can_cancel"]
    assert ctx.q.tick(ctx, NET) and ctx.q.tick(ctx, NET)
    assert ctx.status()["jobs"][0]["state"] == "sent"
    assert ctx.approve(SEND, "approval") == results[0]
    assert not ctx.q.tick(ctx, NET) and ctx.posts == [("c", SEND["text"])]


def test_schedule_and_channel_isolation(ctx):
    draft = ctx.q.preview(ctx.chat, "unrelated")
    foreign = ctx.q.confirm(draft["draft_id"])
    assert not ctx.status()["jobs"] and "unrelated" not in str(ctx.status())
    with pytest.raises(ValueError):
        social.social_preview(ctx.data, {"op": "cancel", "job_id": foreign["id"]})
    ctx.q.cancel(foreign["id"])
    job = ctx.approve(SCHEDULE)
    with pytest.raises(ValueError, match="授权页"):
        ctx.q.cancel(job["job_id"])
    status = ctx.status()["jobs"]
    assert len(status) == 1 and status[0]["can_cancel"] and status[0]["job_id"] == job["job_id"]
    ctx.now += 10_000
    assert not ctx.q.tick(ctx, NET)
    ctx.now += 1_000
    assert ctx.q.tick(ctx, NET)
    with pytest.raises(ValueError):
        social.social_preview(ctx.data, {"op": "cancel", "job_id": job["job_id"]})
    assert ctx.posts == [("c", SEND["text"])]


@pytest.mark.parametrize("payload", [AUTO, SCHEDULE])
def test_cancel_during_preflight_after_unbind(ctx, payload):
    item = ctx.approve(payload)
    rule = payload["op"] == "auto_reply"
    action = (
        {"op": "revoke", "rule_id": item["rule_id"]}
        if rule
        else {"op": "cancel", "job_id": item["job_id"]}
    )
    p = social.social_preview(ctx.data, action)
    ctx.now += 11_000
    if rule:
        ctx.incoming("a")
        assert ctx.tick() == 1
    checking = ctx.q.claim()
    ctx.db.executescript("DELETE FROM identities")
    assert social.social_preview(ctx.data, action) == p
    result = social.social_execute(ctx.data, "cancelled", action, p)
    assert result["state"] == ("revoked" if rule else "cancelled")
    assert not ctx.q.transition(checking, "checking", "sending")
    assert ctx.status()["jobs"][0]["state"] == "cancelled"
    if rule:
        assert ctx.status()["rules"][0]["state"] == "revoked"
    assert not ctx.q.tick(ctx, NET) and not ctx.posts


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM identities",
        "UPDATE identities SET enabled_since_ms=999",
        "UPDATE people SET alias='其他人'",
        "UPDATE accounts SET network='Other'",
        "UPDATE chats SET active=0",
        "UPDATE chats SET kind='group'",
        "UPDATE chats SET title='新名字'",
        """INSERT INTO chats(account_id,id,title,kind) VALUES('wx','c2','小林','single');
       INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,is_sender,kind)
       VALUES('wx','c2','seed',1,'fixture','friend',0,'TEXT');""",
    ],
)
def test_target_drift_at_approval_and_delivery(ctx, change):
    preview = social.social_preview(ctx.data, SEND)
    ctx.approve(SEND)
    ctx.db.executescript(change)
    with pytest.raises(ValueError):
        social.social_execute(ctx.data, "second", SEND, preview)
    assert ctx.q.tick(ctx, NET) and not ctx.posts
    assert ctx.status()["jobs"][0]["state"] == "failed"


@pytest.mark.parametrize(
    "mutation",
    [
        {"type": "group"},
        {"isReadOnly": True},
        {"accountID": "different"},
        {"id": "wrong"},
        {"network": "Other"},
        {"title": "renamed"},
    ],
)
def test_live_target_must_match(ctx, mutation):
    ctx.approve(SEND)
    ctx.chat.update(mutation)
    assert ctx.q.tick(ctx, NET) and not ctx.posts


def test_auto_future_verified_live_inbound_only(ctx):
    ctx.incoming("existing", ts=START + 200)
    ctx.approve(AUTO)
    ctx.now += 1000
    for index, kwargs in enumerate(
        [
            {"own": True},
            {"own": None},
            {"sender": "other"},
            {"source": "catchup"},
            {"state": "ready"},
            {"state": "review"},
            {"ts": START},
            {"ts": START - 1},
            {"kind": "NOTICE"},
            {"kind": "UNKNOWN"},
            {"deleted": 1},
            {"deleted": 2},
            {"edit": "now"},
            {"text": "无关键词"},
            {"text": None},
        ]
    ):
        ctx.incoming(str(index), **kwargs)
    assert not ctx.tick() and not ctx.q.jobs()
    ctx.incoming("new")
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: ctx.tick(), range(4))) == 1
    assert ctx.q.tick(ctx, NET) and ctx.q.tick(ctx, NET)
    assert ctx.posts == [("c", SEND["text"])]
    assert ctx.status()["rules"][0]["state"] == "sent"
    assert "你好，最近如何" not in str(ctx.status())
    ctx.incoming("more")
    assert not ctx.tick() and not ctx.q.tick(ctx, NET)


def test_two_rules_do_not_reply_twice_to_same_message(ctx):
    ctx.approve(AUTO)
    ctx.approve({**AUTO, "keyword": None}, "second")
    ctx.now += 500
    ctx.incoming("new")
    assert ctx.tick() == 1 and not ctx.tick()
    assert ctx.q.tick(ctx, NET) and ctx.q.tick(ctx, NET)
    assert ctx.posts == [("c", SEND["text"])]


@pytest.mark.parametrize(
    "mutation",
    [
        {"isSender": True},
        {"isSender": None},
        {"id": "wrong"},
        {"chatID": "wrong"},
        {"accountID": "wrong"},
        {"senderID": "wrong"},
        {"isHidden": True},
        {"isDeleted": True},
        {"editedTimestamp": "now"},
        {"text": "你好 changed"},
        {"timestamp": "invalid"},
        {"type": "NOTICE"},
    ],
)
def test_auto_recheck_remote_message(ctx, mutation):
    ctx.approve(AUTO)
    ctx.now += 500
    ctx.incoming("new")
    assert ctx.tick() == 1
    ctx.messages["new"].update(mutation)
    assert ctx.q.tick(ctx, NET) and not ctx.posts
    assert ctx.status()["rules"][0]["state"] == "failed"


def test_revoked_and_expired_rules(ctx):
    rule = ctx.approve(AUTO)
    ctx.approve({"op": "revoke", "rule_id": rule["rule_id"]}, "revoke")
    ctx.approve(AUTO, "expire")
    ctx.now += 500
    ctx.incoming("new")
    ctx.now = AUTO["due_ms"]
    assert not ctx.tick() and not ctx.posts
    assert {r["state"] for r in ctx.status()["rules"]} == {"revoked", "expired"}


def test_expiry_during_lookup(ctx, monkeypatch):
    ctx.approve(AUTO)
    ctx.now += 500
    ctx.incoming("new")
    assert ctx.tick() == 1

    def delayed(*args, **kwargs):
        ctx.now = AUTO["due_ms"]
        return ctx.messages["new"]

    monkeypatch.setattr(ctx, "_request", delayed)
    assert ctx.q.tick(ctx, NET) and not ctx.posts
    assert ctx.status()["rules"][0]["state"] == "expired"


def test_ambiguous_post_no_retry(ctx, monkeypatch):
    ctx.approve(SEND)

    def interrupted(*args):
        ctx.posts.append(args)
        raise BeeperError("simulated")

    monkeypatch.setattr(ctx, "send", interrupted)
    assert ctx.q.tick(ctx, NET)
    ctx.now += 60_000
    assert not ctx.q.tick(ctx, NET) and not ctx.tick()
    assert len(ctx.posts) == 1 and ctx.status()["jobs"][0]["state"] == "unknown"
    ctx.now += 60_000
    with pytest.raises(ValueError):
        ctx.approve(SEND, "offline")


@pytest.mark.parametrize(
    "payload",
    [
        {**AUTO, "due_ms": START + 86_400_001},
        {**AUTO, "due_ms": START},
        {**AUTO, "keyword": "  "},
        {**AUTO, "text": ""},
        {**SCHEDULE, "due_ms": True},
        {**SEND, "due_ms": START + 100},
        {**SEND, "person_id": "unbound"},
    ],
)
def test_invalid_approval(ctx, payload):
    with pytest.raises(ValueError):
        social.social_preview(ctx.data, payload)
    assert not ctx.q.jobs()


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE messages SET deleted=1 WHERE id='new'",
        "UPDATE messages SET text='你好改过' WHERE id='new'",
        "UPDATE message_work SET state='review'",
        "DELETE FROM identities",
    ],
)
def test_recheck_local_message_after_final_get(ctx, monkeypatch, change):
    ctx.approve(AUTO)
    ctx.now += 500
    ctx.incoming("new")
    assert ctx.tick() == 1

    def delayed(*args, **kwargs):
        ctx.db.executescript(change)
        return ctx.messages["new"]

    monkeypatch.setattr(ctx, "_request", delayed)
    assert ctx.q.tick(ctx, NET) and not ctx.posts
    assert ctx.status()["rules"][0]["state"] == "failed"


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE jobs SET text='changed'",
        "UPDATE jobs SET due=due-1",
        "UPDATE social_actions SET target_ref='changed'",
    ],
)
def test_authorization_locked_to_target_time_and_content(ctx, change):
    ctx.approve(SCHEDULE)
    ctx.now += 11_000
    with ctx.q.db(True) as db:
        db.execute(change)
    assert ctx.q.tick(ctx, NET) and not ctx.posts
    assert ctx.status()["jobs"][0]["state"] == "failed"


def test_idle_status_and_tick_do_not_create_outbox(tmp_path):
    assert not social.social_tick(tmp_path)
    assert social.social_status(tmp_path) == {"jobs": [], "rules": [], "worker_alive": False}
    assert not list(tmp_path.iterdir())
