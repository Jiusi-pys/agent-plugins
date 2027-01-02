"""Check the installed portable package and probe its local tools without reading messages."""

import asyncio
import json
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check():
    profile = Path.home() / ".hermes/profiles/social"
    package = profile / "plugins/wechat"
    expected = Path(__file__).resolve().parent / "wechat"
    for path in expected.rglob("*"):
        if path.is_file() and (package / path.relative_to(expected)).read_bytes() != path.read_bytes():
            raise RuntimeError(f"Different installed file: {path.relative_to(expected)}")
    server = json.loads((package / "mcp.json").read_text())["mcpServers"]["wechat"]
    if server["command"] != "sh" or server["args"] != [
        "-c",
        'exec "$HOME/projects/beeper-personal/scripts/run.sh" stdio-social',
    ]:
        raise RuntimeError("Unexpected transport")
    params = StdioServerParameters(command=server["command"], args=server["args"], cwd=package)
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        found = {t.name for t in (await session.list_tools()).tools}
        expected_tools = {
            "archive_status",
            "list_archived_chats",
            "get_archived_messages",
            "search_archived_messages",
            "list_wechat_followups",
            "get_wechat_followup",
            "list_wechat_contacts",
            "get_wechat_contact",
            "list_wechat_rules",
            "list_wechat_sources",
            "manage_wechat_contact",
            "manage_wechat_followup",
        }
        if found != expected_tools:
            raise RuntimeError("Unexpected management tools")
        result = await session.call_tool("list_wechat_rules", {})
        if result.isError:
            raise RuntimeError("Cannot query local templates")
        rules = result.structuredContent
        modes = {
            "classmate": "notify_only",
            "leader": "notify_only",
            "friend": "notify_only",
            "close_friend": "notify_only",
            "family": "planning",
            "partner": "planning",
            "merchant": "excluded",
            "stranger": "excluded",
        }
        lifecycle = rules["lifecycle"]
        if (
            not lifecycle.get("audit", {}).get("enabled")
            or lifecycle["audit"]["path"] != "/audit"
            or lifecycle["audit"]["automatic_writes"] != lifecycle["automatic_writes"]
            or lifecycle["mode"] != ("apple" if lifecycle["automatic_writes"] else "simulation")
            or lifecycle["poll"].get("strategy") != "database"
        ):
            raise RuntimeError("Unexpected lifecycle policy")
        print("Context worker alive:", lifecycle.get("worker_alive"), lifecycle["mode"])
        overview = await session.call_tool("list_wechat_rules", {"scheduler": True})
        if overview.isError:
            raise RuntimeError("Cannot query the check queues")
        stats = overview.structuredContent["scheduler"]
        if (
            not stats["enabled"]
            or "rows" in stats
            or [(q["interval_seconds"], q["wait_seconds"]) for q in stats["queues"]]
            != [(30, 1), (300, 5), (1800, 30), (3600, 120), (None, None)]
        ):
            raise RuntimeError("Unexpected scheduler policy")
        print("Database check queues:", len(stats["queues"]), "tracked:", stats["tracked"])
        policy = rules["inbox_policy"]
        if (
            not rules["role_enabled"]
            or policy["analysis_policy"]["per_message_requires"] != "leader.create"
            or policy["analysis_policy"]["automatic_local_plans"]
            or policy["analysis_policy"]["daily_plan_selection"] != ["family", "partner", "close_friend"]
            or policy["relation_modes"] != modes
            or policy["relationship_model"] != "unordered_set"
            or policy["exclusive_tags"]["stranger"]["compatible_with"] != ["silent"]
            or policy["merge"]["tag_wait_ms"] != "min_non_null"
            or policy["default_mode"] != "notify_only"
            or set(policy["exclusion_tags"]) != {"merchant", "stranger"}
            or policy["personal_includes_grant_planning"]
            or not policy["manual_followups_allowed"]
        ):
            raise RuntimeError("Unexpected inbox permissions")
        print("Verified relationship modes and manual follow-ups")
        print(len(found), "tools,", len(rules["tags"]), "tags,", len(rules["events"]), "event types")


if __name__ == "__main__":
    asyncio.run(check())
