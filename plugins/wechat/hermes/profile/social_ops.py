"""Hermes social operations. Fixed read-only checks. Never return contacts or message bodies."""

import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

HOME = Path.home()
LOCAL = HOME / ".local/state/beeper-personal"
PROFILE = Path(__file__).resolve().parent.parent
SERVER = FastMCP("social_ops")
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
ZONE = ZoneInfo("Asia/Shanghai")


def systemctl(*args):
    try:
        res = subprocess.run(
            ["/usr/bin/systemctl", "--user", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def stamp(t):
    return datetime.fromtimestamp(t, ZONE).isoformat(timespec="seconds")


@SERVER.tool(annotations=READ)
def social_health() -> dict:
    """只读检查社交项目、同步心跳、微信跟进数、服务与备份计划。无账号、联系人或正文。"""
    result = {
        "checked": stamp(time.time()),
        "mode": "local_simulation",
        "message_sending": False,
    }
    names = [
        "sync.service",
        "dashboard.service",
        "http.service",
        "tunnel.service",
        "backup.timer",
        "worker.service",
        "eventkit.service",
    ]
    states = systemctl("is-active", *["beeper-personal-" + n for n in names]).splitlines()
    result["services"] = dict(zip(names, states)) if len(states) == len(names) else {"state": "unknown"}
    result["next_backup"] = (
        systemctl(
            "show",
            "beeper-personal-backup.timer",
            "--property=NextElapseUSecRealtime",
            "--value",
        )
        or None
    )
    result["free_GiB"] = round(shutil.disk_usage(LOCAL).free / 2**30, 1)
    folder = LOCAL / "backups"
    for key, pattern in (
        ("last_weekly_or_full_backup", "archive-*.sqlite3"),
        ("last_verified_snapshot", "verified-*.sqlite3"),
    ):
        files = [f for f in folder.glob(pattern) if f.is_file()]
        result[key] = stamp(max(f.stat().st_mtime for f in files)) if files else None
    try:
        with closing(
            sqlite3.connect((LOCAL / "archive.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.execute("BEGIN")
            result["schema_version"] = db.execute("PRAGMA user_version").fetchone()[0]
            meta = dict(
                db.execute("select key,value from meta where key in ('ws','heartbeat','last_error')")
            )
            result["sync"] = {
                "ws": meta.get("ws", "unknown"),
                "alive": 0 <= time.time() - int(meta.get("heartbeat") or 0) < 120,
                "error": bool(meta.get("last_error")),
            }
            result["bound"] = db.execute("select count(*) from people").fetchone()[0]
            result["wechat_chats"] = db.execute(
                "select count(*) from chats join accounts using(account_id) where network='WeChat'"
            ).fetchone()[0]
            result["pending"] = dict(
                db.execute("select kind,count(*) from followups where state='pending' group by kind")
            )
            result["simulated"] = db.execute(
                "select count(*) from reminder_links r join followups f using(followup_id) where r.sync_state='simulated' and f.state='pending'"
            ).fetchone()[0]
    except (sqlite3.Error, ValueError):
        result["archive"] = "unavailable"
    status = LOCAL / "eventkit" / "status.json"
    if status.is_file():
        try:
            obj = json.loads(status.read_text())
            result["apple"] = {
                k: obj[k]
                for k in (
                    "checked_at",
                    "authorization",
                    "accessible_lists",
                    "writable_lists",
                    "icloud_lists",
                    "write_enabled",
                    "bridge_version",
                )
                if k in obj
            }
            result["apple"]["fresh"] = (
                0 <= time.time() - datetime.fromisoformat(obj["checked_at"]).timestamp() <= 360
            )
        except (ValueError, OSError, KeyError, TypeError):
            result["apple"] = "no verified status"
    else:
        result["apple"] = "unverified"
    return result


@SERVER.tool(annotations=READ)
def social_handbook() -> dict:
    """读取社交管家的本地项目架构、运行约束、维护与故障排查手册。"""
    return {"handbook": (PROFILE / "workspace/AGENTS.md").read_text()}


if __name__ == "__main__":
    os.umask(0o077)
    SERVER.run(transport="stdio")
