"""Real subscription frames with a synthetic, read-only upstream and disposable archive."""

import json
import threading
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from websockets.sync.server import serve

from beeper_personal import followup_store as board
from beeper_personal.archive import Archive
from beeper_personal.beeper import Unavailable
from beeper_personal.sync import Sync, websocket_events
from beeper_personal.wechat_listener import WeChatInbox

T = datetime.fromisoformat("2031-01-02T10:00:00+08:00")
START = int(T.timestamp())
KEY = ("a", "chat")


def message(mid, body, seconds=0, **kwargs):
    return {
        "id": mid,
        "text": body,
        "senderID": "friend",
        "type": "TEXT",
        "isSender": False,
        "accountID": "a",
        "chatID": "chat",
        "timestamp": (T + timedelta(seconds=seconds)).isoformat(),
        **kwargs,
    }


class API:
    def __init__(self):
        self.items = [message("historical", "能把资料发我吗？", -10000)]
        self.calls = []
        self.network = "WeChat"
        self.missing = False

    def accounts(self):
        return [{"accountID": "a", "network": "WeChat"}]

    def get_chat(self, cid):
        return {"id": cid, "accountID": "a", "network": self.network, "type": "single", "title": "Demo"}

    def chat_page(self, aid, cursor=None):
        return [self.get_chat("chat")], None

    def lookup(self, cid, mid):
        if self.missing:
            raise Unavailable("temporarily unavailable")
        self.calls.append(mid)
        return next(m for m in self.items if m["id"] == mid)

    def message_page(self, cid, cursor):
        return self.items, None


def frames(s, ids):
    def handler(ws):
        assert ws.request.headers["Authorization"] == "Bearer fixture"
        assert json.loads(ws.recv(timeout=2))["chatIDs"] == ["*"]
        ws.send(json.dumps({"type": "subscriptions.updated"}))
        payload = {
            "type": "message.upserted",
            "chatID": "chat",
            "ids": ids,
            "entries": [{"id": "arrived", "senderID": "lie", "isSender": True}],
        }
        ws.send(json.dumps(payload))
        ws.send(json.dumps(payload))

    with serve(handler, "127.0.0.1", 0) as srv:
        thread = threading.Thread(target=srv.serve_forever)
        thread.start()
        try:
            for frame in websocket_events(
                "fixture", f"ws://127.0.0.1:{srv.socket.getsockname()[1]}/v1/ws"
            ):
                s.event(frame)
        finally:
            srv.shutdown()
            thread.join(timeout=3)


def drain(s):
    for _ in range(100):
        if not s.step():
            return
    pytest.fail("worker did not settle")


def sync(archive, api):
    return Sync(archive, api, {"WeChat"}, inbox=WeChatInbox(archive))


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    now = [START]
    monkeypatch.setattr(board, "milliseconds", lambda: now[0] * 1000)
    with closing(Archive(tmp_path / "archive.sqlite3", lambda: now[0])) as a:
        api = API()
        s = sync(a, api)
        s.event({"type": "subscriptions.updated"})
        drain(s)
        db = a.db
        assert not board.state(db)["people"] and not api.calls
        pk = board.state(db)["candidates"][0]["msg_pk"]
        person = board.change(
            db,
            {
                "op": "person",
                "msg_pk": pk,
                "alias": "小林",
                "primary_tag": "classmate",
                "tags": ["course_team"],
                "wait_minutes": 2,
            },
        )["person_id"]
        yield a, api, s, now, person
        assert not db.execute("pragma foreign_key_check").fetchall()


def test_live_to_local_simulation_and_replay(ctx):
    a, api, s, now, person = ctx
    api.items[:0] = [
        message("none", "无方向", isSender=None),
        message("blocked", "你好吗？", senderID="other"),
        message("notice", "你好吗？", type="NOTICE"),
        message("arrived", "能把实验数据发给我吗？"),
    ]
    frames(s, ["arrived", "none", "blocked", "notice", "arrived"])
    drain(s)
    assert api.calls.count("arrived") == 1
    panel = board.state(a.db)
    assert panel["counts"]["reply"] == 1 and panel["counts"]["review"] == 1
    assert not panel["reminders"]
    assert a.db.execute("select count(*) from messages").fetchone()[0] == 5
    assert a.db.execute("select count(*) from action_runs").fetchone()[0] == 2
    s.event({"type": "offline"})
    now[0] += 130
    drain(s)
    assert not board.state(a.db)["reminders"]
    s2 = sync(a, api)
    frames(s2, ["arrived"])
    drain(s2)
    panel = board.state(a.db)
    assert len(panel["reminders"]) == 1
    assert panel["reminders"][0]["person_id"] == person
    assert (
        a.db.execute("select count(*) from message_work where change_key='initial'").fetchone()[0] == 2
    )
    api.items.insert(0, message("reply", "好，我下午四点前发给你。", 135, isSender=True, senderID="me"))
    now[0] += 10
    frames(s2, ["reply"])
    drain(s2)
    panel = board.state(a.db)
    assert not panel["reminders"] and panel["counts"]["pending"] == 1
    assert panel["items"][0]["kind"] == "task" and panel["items"][0]["stage"] == "active"
    assert a.db.execute("select count(*) from reminder_links").fetchone()[0] == 1


def test_verified_chat_and_no_historical_replay(ctx):
    a, api, s, now, _ = ctx
    api.items.insert(0, message("new", "约个时间吗？"))
    a.upsert(KEY, api.items)
    api.network = "other"
    assert s.inbox.process_one(api, START * 1000)
    assert not api.calls and not board.state(a.db)["items"]
    api.network = "WeChat"
    api.missing = True
    assert s.inbox.process_one(api, (START + 31) * 1000)
    assert not board.state(a.db)["items"]
    api.missing = False
    now[0] += 65
    drain(s)
    assert len(board.state(a.db)["items"]) == 1
    assert api.calls == ["new"]
    a.delete(KEY, ["new"])
    drain(s)
    assert not board.state(a.db)["items"]
    assert not board.detail(a.db, 1)["messages"]


def test_binding_and_manual_dedupe(ctx):
    a, _api, s, now, person = ctx
    db = a.db
    req = {
        "op": "person",
        "alias": "example",
        "person_id": person,
        "primary_tag": "family",
        "include": ["material_request"],
        "exclude": ["plan_confirm"],
        "muted": True,
    }
    req["rule_version"] = board.relationships(db)["people"][0]["rule_version"]
    board.change(db, req)
    assert (
        board.state(db)["people"][0]["muted"]
        and not db.execute("select * from effective_subscriptions").fetchall()
    )
    req["rule_version"] = board.relationships(db)["people"][0]["rule_version"]
    board.change(db, {**req, "muted": False})
    assert db.execute("select count(*) from effective_subscriptions").fetchone()[0] == 4
    pk = board.recent(db, person, "资料")["messages"][0]["msg_pk"]
    body = {
        "op": "manual",
        "msg_pk": pk,
        "person_id": person,
        "kind": "task",
        "due_ms": (START + 100) * 1000,
    }
    fid = board.change(db, body)["followup_id"]
    with pytest.raises(ValueError):
        board.change(db, body)
    now[0] += 120
    drain(s)
    assert len(board.state(db)["reminders"]) == 1
    board.change(db, {"op": "done", "followup_id": fid, "revision": 1})
    assert not board.state(db)["reminders"]
    with pytest.raises(ValueError):
        board.change(db, {"op": "reopen", "followup_id": fid, "revision": 1})


def test_explicit_history_pass_never_enqueues_even_for_bound_sender(ctx):
    a, api, *_ = ctx
    api.items.insert(0, message("history-only", "能帮我发一下课件吗？"))
    assert not a.page(api, KEY, history=True)
    assert a.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
    assert not a.db.execute("SELECT 1 FROM message_work").fetchone()
    assert not board.state(a.db)["items"]
