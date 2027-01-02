"""Launch a real stdio server in an empty home without any credentials."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from beeper_personal.archive import Archive

SOCIAL = {
    "archive_status",
    "list_archived_chats",
    "get_archived_messages",
    "search_archived_messages",
    "list_wechat_followups",
    "get_wechat_followup",
    "list_wechat_contacts",
    "get_wechat_contact",
    "list_wechat_sources",
    "list_wechat_rules",
    "manage_wechat_contact",
    "manage_wechat_followup",
}


def test_social_stdio(tmp_path):
    data = tmp_path / ".local/state/beeper-personal"
    config = tmp_path / ".config/beeper-personal"
    data.mkdir(parents=True)
    config.mkdir(parents=True)
    with closing(Archive(data / "archive.sqlite3")) as store:
        store.db.execute("INSERT INTO accounts(account_id,network) VALUES ('other','Telegram')")
        store.db.commit()
    args = [sys.executable, "-B", "-m", "beeper_personal", "stdio-social"]
    env = {
        "HOME": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PATH": os.defpath,
    }
    (config / "networks").write_text("Telegram\n")
    denied = subprocess.run(
        args, check=False, env=env, input="", capture_output=True, text=True, timeout=15
    )
    assert denied.returncode and "WeChat is not enabled" in denied.stderr
    (config / "networks").write_text("WeChat\nTelegram\n")

    async def inspect():
        params = StdioServerParameters(command=args[0], args=args[1:], env=env)
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == SOCIAL
            rules = await session.call_tool("list_wechat_rules", {})
            assert len(rules.structuredContent["events"]) == 5
            status = await session.call_tool("archive_status", {})
            assert not status.isError
            assert "Telegram" not in json.dumps(status.structuredContent)
            assert (await session.call_tool("list_archived_chats", {"account_id": "other"})).isError

    asyncio.run(inspect())
    assert not (data / "outbox.sqlite3").exists()


def test_portable_hermes_package_matches_profile_and_skills():
    import runpy

    root = Path(__file__).resolve().parents[1] / "hermes"
    release = runpy.run_path(str(root / "export.py"))
    for path, data in release["files"]():
        assert (root / "wechat" / path).read_bytes() == data
    source = (root / "configure_social.py").read_text()
    import ast

    tools = next(
        statement
        for statement in ast.parse(source).body
        if isinstance(statement, ast.Assign) and getattr(statement.targets[0], "id", None) == "TOOLS"
    )
    assert set(ast.literal_eval(tools.value)) == SOCIAL
    mcp = json.loads((root / "wechat/mcp.json").read_text())
    assert mcp["mcpServers"]["wechat"]["args"][-1].endswith(" stdio-social")
