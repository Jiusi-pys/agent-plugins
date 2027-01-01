"""Check both SSH stdio modes without printing any personal data."""

import argparse
import asyncio
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(host: str, launcher: str):
    for mode in ("stdio", "stdio-write"):
        params = StdioServerParameters(
            command="ssh",
            args=[
                "-T",
                "-o",
                "BatchMode=yes",
                host,
                launcher,
                mode,
            ],
            env={"PROGRAMDATA": os.environ["PROGRAMDATA"]} if os.name == "nt" else None,
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            tools = await session.list_tools()
            info = (await session.call_tool("beeper_status", {})).structuredContent
            assert info["writable"] == (mode == "stdio-write")
            assert info["queue"]["worker_alive"]
            archive = await session.call_tool("archive_status", {})
            assert not archive.isError and archive.structuredContent["worker_alive"]
            print(mode, len(tools.tools), "tools, worker and sync alive")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH destination, for example beeper@beeper-host")
    parser.add_argument("launcher", help="Absolute path to scripts/run.sh on the Beeper host")
    args = parser.parse_args()
    asyncio.run(main(args.host, args.launcher))
