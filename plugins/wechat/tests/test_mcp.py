from fake_beeper import ACCOUNT_ID, CHAT, CHAT_ID, fake_beeper
from starlette.testclient import TestClient

from beeper_personal.beeper import Beeper
from beeper_personal.queue import Queue, stamp
from beeper_personal.server import http_app

READER = "r" * 40
WRITER = "w" * 40
HEAD = {"Accept": "application/json, text/event-stream"}
NETWORKS = {"WeChat"}


def request(c, token=WRITER, method="tools/list", params=None, **headers):
    return c.post(
        "/mcp",
        headers={**HEAD, "authorization": "Bearer " + token, **headers},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def call(c, name, token=WRITER, fail=False, **args):
    r = request(c, token, "tools/call", {"name": name, "arguments": args})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["isError"] == fail, result
    return result.get("structuredContent")


def test_queue_visibility_before_limit(tmp_path):
    q = Queue(tmp_path / "test.db")
    visible = q.confirm(q.preview(CHAT, "visible", stamp(q.now() + 3600))["draft_id"])
    other = {**CHAT, "network": "Telegram", "accountID": "other", "id": "other-chat"}
    hidden = q.confirm(q.preview(other, "hidden")["draft_id"])
    assert q.jobs(limit=1) == [hidden]
    assert q.history(limit=1)[0]["job_id"] == hidden["id"]
    assert q.status()["counts"] == {"queued": 2}
    assert q.jobs(allowed=set()) == []
    assert q.history(allowed=set()) == []
    assert q.history(hidden["id"], allowed=NETWORKS) == []
    assert q.status(allowed=set())["counts"] == {}
    with fake_beeper() as (url, token, sent):
        api = Beeper(url, token)
        app = http_app(api, q, NETWORKS, READER, WRITER)
        with TestClient(app, base_url="http://127.0.0.1:8000") as c:
            for role in (READER, WRITER):
                jobs = call(c, "list_scheduled_messages", role, state="queued", limit=1)
                assert jobs["jobs"] == [visible]
                events = call(c, "get_execution_history", role, limit=1)["events"]
                assert [e["job_id"] for e in events] == [visible["id"]]
                assert call(c, "beeper_status", role)["queue"]["counts"] == {"queued": 1}
                call(c, "get_execution_history", role, job_id=hidden["id"], fail=True)
        api.close()
        assert not sent


def test_mcp_end_to_end(tmp_path):
    now = [1900000000]
    q = Queue(tmp_path / "test.db", lambda: now[0])
    with fake_beeper() as (url, token, sent):
        api = Beeper(url, token)
        q.tick(api, NETWORKS)
        app = http_app(api, q, NETWORKS, READER, WRITER)
        with TestClient(app, base_url="http://127.0.0.1:8000") as c:
            assert request(c, token="bad").status_code == 401
            assert request(c, host="elsewhere").status_code == 403
            assert request(c, origin="https://malicious.invalid").status_code == 403
            assert c.post("/mcp?token=bad").status_code == 404
            assert c.get("/mcp").status_code == 401

            def tools(token):
                return {t["name"] for t in request(c, token).json()["result"]["tools"]}

            assert "confirm_message" in tools(WRITER)
            assert "confirm_message" not in tools(READER)
            assert call(c, "beeper_status", READER)["queue"]["worker_alive"]
            assert call(c, "list_accounts")["accounts"][0]["accountID"] == ACCOUNT_ID
            target = {"account_id": ACCOUNT_ID, "chat_id": CHAT_ID}
            assert call(c, "list_chats", account_id=ACCOUNT_ID)["chats"][0]["id"] == CHAT_ID
            assert call(c, "get_messages", **target)["messages"][0]["text"] == "hello"
            assert call(c, "search_messages", account_id=ACCOUNT_ID, query="hello")["messages"]
            call(c, "list_chats", account_id="other", fail=True)
            call(c, "get_messages", limit=-1, **target, fail=True)
            call(c, "send_message", READER, fail=True, text="bad", **target)
            call(c, "send_message", fail=True, account_id="other", chat_id=CHAT_ID, text="bad")
            draft = call(c, "schedule_message", text="first", send_at=stamp(now[0] + 30), **target)
            call(c, "confirm_message", READER, draft_id=draft["draft_id"], fail=True)
            assert not q.jobs() and not sent
            job = call(c, "confirm_message", draft_id=draft["draft_id"])
            assert job["state"] == "queued"
            edit = call(
                c,
                "update_scheduled_message",
                job_id=job["id"],
                send_at=stamp(now[0] + 60),
                text="changed",
            )
            call(c, "confirm_message", draft_id=edit["draft_id"])
            now[0] += 30
            assert not q.tick(api, NETWORKS)
            now[0] += 30
            assert q.tick(api, NETWORKS) and q.tick(api, NETWORKS)
            assert sent == [{"text": "changed", "chatID": CHAT_ID}]
            assert call(c, "get_scheduled_message", job_id=job["id"])["state"] == "sent"
            assert call(c, "get_execution_history", job_id=job["id"])["events"][0]["state"] == "sent"
            immediate = call(c, "send_message", text="immediate", **target)
            job2 = call(c, "confirm_message", draft_id=immediate["draft_id"])
            call(c, "cancel_scheduled_message", job_id=job2["id"])
            assert not q.tick(api, NETWORKS)
            assert len(call(c, "list_scheduled_messages")["jobs"]) == 2
        api.close()
