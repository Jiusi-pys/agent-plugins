"""Check local MCP archive coverage. No chat identifiers or contents in output."""

import asyncio
import sqlite3
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def check(session):
    async def call(name, **args):
        result = await session.call_tool(name, args)
        if result.isError:
            raise RuntimeError(f"{name} failed")
        return result.structuredContent

    status = await call("archive_status")
    print(
        "Worker:",
        status["worker_alive"],
        "WebSocket:",
        status["ws"],
        "catalog error:",
        status["sync_error"],
    )
    for account in status["accounts"]:
        aid = account["accountID"]
        network = account["network"]
        print(
            network,
            "backfilled",
            account["backfilled"],
            "/",
            account["chats"],
            "messages",
            account["messages"],
            "chat errors",
            account["chat_errors"],
            "range",
            account["oldest"],
            account["newest"],
        )
        local = {}
        offset = 0
        while offset is not None:
            page = await call("list_archived_chats", account_id=aid, offset=offset, limit=50)
            local.update({c["id"]: c for c in page["chats"]})
            offset = page["next_offset"]
        checked = 0
        for chat in local.values():
            if not chat["active"]:
                continue
            messages = await call("get_archived_messages", account_id=aid, chat_id=chat["id"], limit=3)
            for m in messages["messages"]:
                if m["accountID"] != aid or m["chatID"] != chat["id"]:
                    raise RuntimeError("Archive scope mismatch")
            checked += 1
        await call("search_archived_messages", account_id=aid, query="P1-117", limit=1)
        print(network, "verified local timeline requests:", checked)
    if not status["worker_alive"] or status["sync_error"]:
        raise RuntimeError("Unhealthy archive synchronization")


async def main():
    root = Path.home()
    token = (root / ".config/beeper-personal/read.token").read_text().strip()
    path = root / ".local/state/beeper-personal/archive.sqlite3"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        if (
            db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise RuntimeError("Archive integrity failure")
        if db.execute(
            "SELECT 1 FROM messages WHERE deleted<>0 AND (text IS NOT NULL OR attachments!='[]') LIMIT 1"
        ).fetchone():
            raise RuntimeError("Redaction check failed")
        print("SQLite integrity and redaction OK")
    finally:
        db.close()
    async with (
        httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as client,
        streamable_http_client("http://127.0.0.1:8000/mcp", http_client=client) as (r, w, _),
        ClientSession(r, w) as session,
    ):
        await session.initialize()
        await check(session)


if __name__ == "__main__":
    asyncio.run(main())
