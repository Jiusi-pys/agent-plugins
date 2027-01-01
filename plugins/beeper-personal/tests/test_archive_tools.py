import asyncio
import json
import sqlite3
import time
from contextlib import closing

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from beeper_personal.archive import Archive
from beeper_personal.archive_tools import register


def tools(path, allowed=None):
    mcp = FastMCP()
    register(mcp, path, {"WeChat", "Telegram", "Other"} if allowed is None else allowed)

    def call(name, **kwargs):
        _, data = asyncio.run(mcp.call_tool(name, kwargs))
        return data

    return call


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "local #1.sqlite3"
    Archive(path).close()
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            [("heartbeat", str(int(time.time()))), ("ws", "online")],
        )
        db.executemany(
            "INSERT INTO accounts(account_id,network,last_scan) VALUES(?,?,1234)",
            [("w", "WeChat"), ("t", "Telegram"), ("o", "Other")],
        )
        db.executemany(
            """INSERT INTO chats(account_id,id,title,kind,archived,last_activity,active,backfilled,last_sync)
            VALUES(?,?,?,'single',?,'2026-01-01T00:00:00Z',?,1,1234)""",
            [("w", "a", "文件传输", 1, 0), ("w", "b", "聊天", 0, 1), ("t", "a", "Telegram", 0, 1)],
        )
        db.executemany(
            """INSERT INTO messages(account_id,chat_id,id,ts,timestamp,sender_id,sender_name,is_sender,
            kind,text,attachments,deleted)
            VALUES(?,?,?,1767225600000,'2026-01-01T00:00:00Z','sender','Alice',0,
            'TEXT',?,'[]',?)""",
            [
                ("w", "a", "2", "中文 A", 0),
                ("w", "b", "2", "中文 B", 0),
                ("w", "a", "1", "中文 100%", 0),
                ("w", "a", "9", "已删除", 1),
                ("t", "a", "2", "Telegram", 0),
            ],
        )
    return path


def test_archive_missing(tmp_path):
    source = tmp_path / "absent.sqlite3"
    with pytest.raises(ToolError, match="本地归档"):
        tools(source)("archive_status")
    assert not source.exists()


def test_status_and_network_filter(path):
    call = tools(path, {"WeChat", "Other"})
    status = call("archive_status")
    assert status["worker_alive"] and status["ws"] == "online"
    (account,) = status["accounts"]
    assert (account["accountID"], account["chats"], account["backfilled"], account["messages"]) == (
        "w",
        2,
        2,
        3,
    )
    assert account["oldest"] == account["newest"] == "2026-01-01T08:00:00+08:00"
    for denied in ["o", "t", "unknown"]:
        with pytest.raises(ToolError):
            call("search_archived_messages", account_id=denied, query="test")
    assert tools(path, set())("archive_status")["accounts"] == []


def test_archived_chat_list_and_visibility(path):
    call = tools(path)
    page = call("list_archived_chats", account_id="w", limit=1)
    assert page["next_offset"] == 1
    assert page["chats"][0]["id"] == "b"
    (row,) = call("list_archived_chats", account_id="w", offset=page["next_offset"])["chats"]
    assert row["active"] is False and row["isArchived"] is True
    assert call("list_archived_chats", account_id="w", query="文件")["chats"] == [row]
    history = call("get_archived_messages", account_id="w", chat_id="a")
    assert [m["text"] for m in history["messages"]] == ["中文 A", "中文 100%"]
    assert "已删除" not in json.dumps(history, ensure_ascii=False)
    assert call("get_archived_messages", account_id="t", chat_id="b")["messages"] == []


def test_stable_keyset_pagination_and_literal_search(path):
    call = tools(path)
    before = None
    hits = []
    for _ in range(3):
        page = call("search_archived_messages", account_id="w", query="中文", limit=1, before=before)
        (hit,) = page["messages"]
        hits.append((hit["chatID"], hit["id"]))
        before = page["next_before"]
    assert before is None and hits == [("b", "2"), ("a", "2"), ("a", "1")]
    literal = call("search_archived_messages", account_id="w", query="%")
    assert [m["id"] for m in literal["messages"]] == ["1"]
    assert not call("search_archived_messages", account_id="w", query="' OR 1=1 --")["messages"]
    assert not call("search_archived_messages", account_id="w", query="中文 B", chat_id="a")["messages"]


def test_invalid_input(path):
    call = tools(path)
    for args in [{"limit": 0}, {"limit": 51}, {"before": "???"}, {"before": "e30="}]:
        with pytest.raises(ToolError):
            call("get_archived_messages", account_id="w", chat_id="a", **args)
    with pytest.raises(ToolError):
        call("search_archived_messages", account_id="w", query="  ")
