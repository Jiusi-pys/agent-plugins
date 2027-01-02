"""Read-only smoke test for a running deployment. Never displays messages or secrets."""

import asyncio
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = "http://127.0.0.1:8000/mcp"


async def check(role):
    key = (Path.home() / ".config/beeper-personal" / f"{role}.token").read_text().strip()
    async with (
        httpx.AsyncClient(headers={"Authorization": "Bearer " + key}, trust_env=False) as client,
        streamable_http_client(URL, http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        names = {t.name for t in (await session.list_tools()).tools}
        assert ("confirm_message" in names) == (role == "write")
        info = await session.call_tool("beeper_status", {})
        if info.isError or not info.structuredContent["queue"]["worker_alive"]:
            raise RuntimeError("Beeper or scheduler unavailable")
        archive = await session.call_tool("archive_status", {})
        if archive.isError or not archive.structuredContent["worker_alive"]:
            raise RuntimeError("Archive sync unavailable")
        if "wechat_followups" in archive.structuredContent:
            assert archive.structuredContent["wechat_followups"]["mode"] == "local_simulation"
            assert {"list_wechat_followups", "get_wechat_followup"} <= names
            assert {
                "list_wechat_contacts",
                "get_wechat_contact",
                "list_wechat_rules",
                "list_wechat_sources",
            } <= names
            manage = {"manage_wechat_contact", "manage_wechat_followup"}
            assert names & manage == (manage if role == "write" else set())
            rules = await session.call_tool("list_wechat_rules", {})
            assert not rules.isError and rules.structuredContent["events"]
            contacts = await session.call_tool("list_wechat_contacts", {"limit": 1, "status": "bound"})
            assert not contacts.isError and contacts.structuredContent["total"] >= 0
            panel = await session.call_tool("list_wechat_followups", {"limit": 1})
            if panel.isError or panel.structuredContent["health"]["simulated"] is not True:
                raise RuntimeError("Local follow-up simulation unavailable")
            print(role, "simulated follow-ups OK, pending", panel.structuredContent["total"])
        print(role, len(names), "tools; worker and sync alive")
        if role == "read":
            for account in info.structuredContent["accounts"]:
                if account.get("status") != "connected":
                    continue
                args = {"account_id": account["accountID"], "limit": 1}
                chats = await session.call_tool("list_chats", args)
                if chats.isError:
                    raise RuntimeError("list_chats failed")
                if chats.structuredContent["chats"]:
                    args["chat_id"] = chats.structuredContent["chats"][0]["id"]
                    messages = await session.call_tool("get_messages", args)
                    if messages.isError:
                        raise RuntimeError("get_messages failed")
                    print(account["network"], "chats and messages OK")
                else:
                    print(account["network"], "no recent chats")


async def main():
    for role in ("read", "write"):
        await check(role)


if __name__ == "__main__":
    asyncio.run(main())
