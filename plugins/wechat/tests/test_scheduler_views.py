"""Private queue details stay on the console. MCP queries share only scoped diagnostics."""

import json
import sqlite3
from contextlib import closing

import pytest
import test_management_tools as tools
from starlette.testclient import TestClient
from test_mcp import READER, WRITER, call

from beeper_personal import social_buffer, social_lifecycle, social_scheduler, social_web
from beeper_personal.followup_store import milliseconds

archive = tools.archive
HOST = "100.77.88.99"
RULES = "list_wechat_rules"


@pytest.fixture
def owner(archive, monkeypatch):
    monkeypatch.setattr(social_web, "allowed", lambda *_: True)
    with TestClient(
        social_web.create_app(archive.parent, HOST), base_url=f"http://{HOST}:8766"
    ) as client:
        yield client


@pytest.fixture
def projected(archive):
    # A completed DB check followed by a second wake, with an overdue P0 target.
    start = milliseconds() - 60_000
    with closing(sqlite3.connect(archive)) as db:
        db.row_factory = sqlite3.Row
        with db:
            social_lifecycle.enable(db, start - 120_000)
            social_buffer.ensure(db, start)
            social_scheduler.ensure(db, start)
            social_scheduler.wake(db, "a", "d", start)
        social_scheduler.tick(db, start)
        with db:
            social_scheduler.wake(db, "a", "d", start + 1000)
        yield
        assert db.execute("SELECT count(*) FROM social_db_checks").fetchone()[0] == 1


def test_disabled_scheduler_snapshot_is_passive(owner):
    disabled = owner.get("/api/scheduler").json()
    assert disabled["enabled"] is False and not disabled["rows"] and not disabled["recent"]


def test_scheduler_console_access_and_read_only_api(owner, projected, monkeypatch):
    ui = owner.get("/scheduler")
    assert ui.status_code == 200 and "检查调度" in ui.text and "排队目标" in ui.text
    assert "unsafe-inline" not in ui.headers["content-security-policy"]
    assert "__NONCE__" not in ui.text
    api = owner.get("/api/scheduler")
    assert api.status_code == 200 and api.headers["cache-control"] == "no-store"
    data = api.json()
    assert data["rows"][0]["alias"] == "同名" and data["rows"][0]["priority"] == "P0"
    assert data["queued"] == data["overdue"] == 1
    assert data["recent"][0]["alias"] == "同名" and data["checks_hour"] == 1
    assert "csrf" not in data and "历史正文" not in api.text
    assert owner.get("/api/scheduler?private=true").status_code == 400
    assert owner.post("/api/scheduler", json={}).status_code == 404
    assert owner.get("/api/scheduler", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    monkeypatch.setattr(social_web, "allowed", lambda *_: False)
    assert owner.get("/scheduler").status_code == owner.get("/api/scheduler").status_code == 403


@pytest.mark.parametrize("token", [READER, WRITER])
def test_scheduler_tool_is_minimal_and_explicit(archive, projected, token):
    with tools.gateway(archive) as client:
        regular = call(client, RULES, token)
        assert "scheduler" not in regular and "lifecycle" in regular
        summary = call(client, RULES, token, scheduler=True)
        assert set(summary) == {"scheduler"}
        overview = summary["scheduler"]
        assert overview["tracked"] == overview["queued"] == overview["overdue"] == 1
        assert [q["wait_seconds"] for q in overview["queues"]] == [1, 5, 30, 120, None]
        assert [q["interval_seconds"] for q in overview["queues"]] == [30, 300, 1800, 3600, None]
        assert overview["strategy"] == "database" and overview["source"] == "sqlite"
        assert {"personal", "rows", "recent"}.isdisjoint(overview)
        personal = call(client, RULES, token, scheduler=True, person_id="p")
        row = personal["scheduler"]["personal"]
        assert row["priority"] == "P0" and row["wait_seconds"] == 1 and row["interval_seconds"] == 30
        assert row["status"] == "queued" and row["overdue"]
        assert row["mode"] == "close" and row["latest_message_ms"] == 300
        assert row["last_analyzed_ms"] is None and row["last_analyzed_message_ms"] is None
        assert "analysis_state" in row
        assert not ({"latest_pk", "analyzed_pk"} & row.keys())
        compat = call(client, RULES, token, person_id="p")
        assert compat["lifecycle"]["poll"]["personal"]["priority"] == "P0"
        assert compat["lifecycle"]["poll"]["queues"][-1]["interval_seconds"] is None
        assert not any(
            key in json.dumps(personal, ensure_ascii=False)
            for key in ("person_id", "account_id", "chat_id", "sender_id", "同名", "历史正文", "alias")
        )
        call(client, RULES, token, scheduler=True, person_id="missing", fail=True)


def test_scheduler_tool_denies_other_network_identities(archive, projected):
    with closing(sqlite3.connect(archive)) as db, db:
        db.executescript("""
            INSERT INTO people(person_id,alias) VALUES('telegram-only','他网用户');
            INSERT INTO identities VALUES ('t','same','telegram-only',0);
        """)
    with tools.gateway(archive) as client:
        call(client, RULES, READER, scheduler=True, person_id="telegram-only", fail=True)
