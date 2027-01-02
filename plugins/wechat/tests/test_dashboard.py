"""Local control surface and the read-only MCP projections use the same board."""

from contextlib import closing

import pytest
from starlette.testclient import TestClient
from test_mcp import READER, WRITER, call, request

from beeper_personal import dashboard
from beeper_personal.archive import Archive
from beeper_personal.queue import Queue
from beeper_personal.server import http_app


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "archive.sqlite3"
    with closing(Archive(path)) as store:
        store.db.executescript("""
        INSERT INTO accounts(account_id,network) VALUES('a','WeChat'),('b','Telegram');
        INSERT INTO chats(account_id,id,kind) VALUES ('a','d','single'),('a','g','group'),('b','t','single');
        INSERT INTO messages(account_id,chat_id,id,ts,timestamp,is_sender,kind,text,sender_id) VALUES
            ('a','d','1',100,'now',0,'TEXT','课程安排','friend'),
            ('a','g','2',101,'now',0,'TEXT','群消息','friend'),
            ('b','t','3',102,'now',0,'TEXT','另一账号','friend'),
            ('a','d','4',103,'now',1,'TEXT','本人','me'),
            ('a','d','5',104,'now',NULL,'TEXT','方向未知','unknown');
        """)
    return path


def test_only_same_owner_and_same_origin_can_mutate(archive, monkeypatch):
    root = "http://127.0.0.1:8765"
    headers = {"origin": root, "X-Wechat-Dashboard": "1"}
    with TestClient(dashboard.create_app(archive), base_url=root) as client:
        assert client.get("/api/state").status_code == 403
        monkeypatch.setattr(dashboard, "owner", lambda *_: True)
        assert client.get("/api/state", headers={"host": "example.org"}).status_code == 403
        assert client.get("/api/state", headers={"sec-fetch-site": "cross-site"}).status_code == 403
        assert client.get("/api/state").headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in client.get("/").headers["content-security-policy"]
        info = client.get("/api/state").json()
        assert len(info["candidates"]) == 1 and not info["people"]
        assert client.get("/api/change").status_code == 404
        assert client.post("/api/change", json={}).status_code == 403

        def change(**values):
            return client.post("/api/change", json=values, headers=headers)

        for wrong in (2, 3, 4, 5):
            assert change(op="person", msg_pk=wrong, alias="name", tags=["family"]).status_code == 400
        result = change(op="person", msg_pk=1, alias="name", tags=["family", "classmate"])
        person = result.json()["person_id"]
        assert change(op="person", msg_pk=1, alias="duplicate", tags=["family"]).status_code == 400
        assert not client.get("/api/messages", params={"person_id": person, "q": "群"}).json()[
            "messages"
        ]
        assert change(op="manual", msg_pk=1, person_id=person, kind="task").status_code == 200
        fid = client.get("/api/state").json()["items"][0]["followup_id"]
        assert change(op="send_message", followup_id=fid, revision=1).status_code == 400
        assert change(op="done", followup_id=fid, revision=1).status_code == 200
        assert change(op="reopen", followup_id=fid, revision=1).status_code == 400
        assert client.get("/api/state?filter=history").json()["total"] == 1
        assert client.get("/api/item?id=1").json()["messages"][0]["text"] == "课程安排"
        assert client.get("/api/state?filter=bad").status_code == 400
        assert client.get("/api/state?filter=history&offset=100").json()["items"] == []

    q = Queue(archive.with_name("outbox.sqlite3"))
    for allowed in ({"WeChat"}, {"Telegram"}):
        with TestClient(
            http_app(None, q, allowed, READER, WRITER), base_url="http://127.0.0.1:8000"
        ) as client:
            names = {t["name"] for t in request(client, READER).json()["result"]["tools"]}
            assert ("list_wechat_followups" in names) == ("WeChat" in allowed)
            assert "confirm_message" not in names
            if "WeChat" in allowed:
                assert call(client, "list_wechat_followups", READER, status="history")["total"] == 1
                item = call(client, "get_wechat_followup", READER, followup_id=1)
                assert item["item"]["state"] == "done"
                assert "merge_candidates" not in item
                call(client, "get_wechat_followup", READER, fail=True, followup_id=999)
    assert not q.jobs()


def test_relationships_view_does_not_read_tasks_and_prevents_stale_saves(archive, monkeypatch):
    root = "http://127.0.0.1:8765"
    headers = {"origin": root, "X-Wechat-Dashboard": "1"}
    with TestClient(dashboard.create_app(archive), base_url=root) as client:
        assert client.get("/relationships").status_code == 403
        monkeypatch.setattr(dashboard, "owner", lambda *_: True)
        assert client.get("/relationships", headers={"host": "example.org"}).status_code == 403
        result = client.get("/relationships")
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert "关系管理" in client.get("/").text
        assert (
            client.get(
                "/api/state?scope=relationships", headers={"origin": "https://example.org"}
            ).status_code
            == 403
        )

        def get():
            return client.get("/api/state?scope=relationships").json()

        def save(**fields):
            return client.post(
                "/api/change",
                json={"op": "person", "alias": "新朋友", "tags": ["family"], **fields},
                headers=headers,
            )

        state = get()
        assert set(state) == {"people", "events", "tags", "candidates", "buffer_enabled", "role_enabled"}
        assert state["buffer_enabled"] is state["role_enabled"] is False
        assert {t["tag_id"] for t in state["tags"] if t["excludes_triage"]} == {"merchant", "stranger"}
        assert {t["tag_id"] for t in state["tags"] if t["relation_mode"] == "planning"} == {
            "family",
            "partner",
        }
        for page in (result.text, client.get("/").text):
            assert all(
                word in page
                for word in (
                    "merchant",
                    "stranger",
                    "不自动跟进",
                    "excludes_triage",
                    "notify_only",
                    "intake_mode",
                    "本地计划",
                )
            )
        assert next(t for t in state["tags"] if t["tag_id"] == "silent")["muted"] == 1
        assert "text" not in state["candidates"][0] and len(state["candidates"]) == 1
        reply = next(e for e in state["events"] if e["event_id"] == "reply_needed")
        assert reply["tag_wait_ms"]["family"] == 3600000 and reply["default_wait_ms"] == 7200000
        pid = save(msg_pk=1).json()["person_id"]
        old = get()["people"][0]["rule_version"]
        assert save(person_id=pid).status_code == 400
        assert (
            save(person_id=pid, rule_version=old, muted=True, tags=["family", "course_team"]).status_code
            == 200
        )
        assert save(person_id=pid, rule_version=old, alias="过期提交").status_code == 400
        current = get()["people"][0]
        assert current["alias"] == "新朋友" and current["muted"] and current["rule_version"] != old
        assert current["intake_mode"] == "planning"
        assert client.get("/api/state").json()["people"] == get()["people"]
        assert (
            save(
                person_id=pid,
                rule_version=current["rule_version"],
                tags=["family", "classmate", "family"],
                include=["plan_confirm"],
            ).status_code
            == 200
        )
        current = get()["people"][0]
        assert current["intake_mode"] == "planning"
        assert current["tags"] == current["relations"] == ["classmate", "family"]
        assert "primary_tag" not in current
        for invalid in (["family", "stranger"], ["stranger", "classmate"], ["silent"], []):
            assert (
                save(person_id=pid, rule_version=current["rule_version"], tags=invalid).status_code
                == 400
            )
            assert get()["people"][0] == current
        for group in ("merchant", "stranger"):
            assert (
                save(person_id=pid, rule_version=current["rule_version"], tags=[group]).status_code
                == 200
            )
            current = get()["people"][0]
            assert current["relations"] == [group] and current["tags"] == [group]
            assert current["intake_mode"] == "excluded"
