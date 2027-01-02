"""Hermes social operations. Health, definitions, requests and receipts. Only the separate owner UI can approve."""

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import StrictBool

HOME = Path.home()
LOCAL = HOME / ".local/state/beeper-personal"
PROFILE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOME / "projects/beeper-personal/src"))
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
    """只读检查社交项目、调度队列与等待、同步心跳、微信跟进数、服务与备份计划。无账号、联系人或正文。"""
    result = {
        "checked": stamp(time.time()),
        "mode": "local_simulation",
        "external_actions": "owner_control_page_only",
    }
    names = [
        "sync.service",
        "dashboard.service",
        "http.service",
        "tunnel.service",
        "backup.timer",
        "worker.service",
        "eventkit.service",
        "social-console.service",
        "social-tick.service",
        "social-triage.service",
        "social-context.service",
        "social-digest.service",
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
            from beeper_personal.social_grants import automatic_writes
            from beeper_personal.social_poll import scheduler

            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            result["automatic_writes"] = automatic_writes(db, time.time_ns() // 1000000)
            if result["automatic_writes"]:
                result.update(mode="apple", external_actions="scoped_apple_rules_or_manual_approval")
            result["schema_version"] = db.execute("PRAGMA user_version").fetchone()[0]
            meta = dict(
                db.execute("select key,value from meta where key in ('ws','heartbeat','last_error')")
            )
            result["sync"] = {
                "ws": meta.get("ws", "unknown"),
                "alive": 0 <= time.time() - int(meta.get("heartbeat") or 0) < 120,
                "error": bool(meta.get("last_error")),
            }
            result["scheduler"] = scheduler(db)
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
    # Use the same live, target-bound check as the approval page.
    from beeper_personal.social_approval import capabilities

    result["apple"] = capabilities(LOCAL)["apple"]
    return result


@SERVER.tool(annotations=READ)
def social_decisions(
    msg_pk: int | None = None,
    limit: int = 10,
    digest: StrictBool = False,
    day: str | None = None,
) -> dict:
    """本人询问时按共治记录编号或最近来信查识别、动作、Hook、上报和关联事项。没有原文。
    digest=true 只查脱敏日报与晚间计划候选状态，日期 day 可选（北京时间 YYYY-MM-DD）。不发送日报，不代替本人反馈。"""
    from beeper_personal.followup_store import connect, positive
    from beeper_personal.social_lifecycle import overview as lifecycle
    from beeper_personal.social_triage import overview

    with connect(LOCAL / "archive.sqlite3") as db:
        if digest:
            from beeper_personal import social_view

            if msg_pk is not None:
                raise ValueError("日报不能和消息编号合用")
            return {"digest": social_view.digest(db, day=day)}
        if day is not None:
            raise ValueError("仅日报支持指定日期")
        result = overview(
            db, limit=min(positive(limit), 50), pk=positive(msg_pk) if msg_pk is not None else None
        )
        if msg_pk is not None:
            from beeper_personal.social_audit import summaries

            result["audit"] = summaries(db, None, pk=msg_pk, limit=2)
            result["audit_url"] = _portal() + "/audit#live-" + str(msg_pk)
        if msg_pk is None:
            result["lifecycle"] = lifecycle(db, limit=min(limit, 30))
        return result


@SERVER.tool(annotations=READ)
def social_handbook() -> dict:
    """读取社交管家的本地项目架构、运行约束、维护与故障排查手册。"""
    return {"handbook": (PROFILE / "workspace/AGENTS.md").read_text()}


def _portal():
    url = (HOME / ".config/beeper-personal/social-url").read_text().strip()
    return url


@SERVER.tool(annotations=READ)
def social_capabilities() -> dict:
    """读取外部操作定义、Mac 实时接单状态和私网入口。无联系人或消息正文。"""
    from beeper_personal.social_approval import capabilities

    url = _portal()
    return {
        **capabilities(LOCAL),
        "pages": {
            page: url + "/" + page
            for page in (
                "users",
                "events",
                "actions",
                "hooks",
                "capabilities",
                "decisions",
                "lifecycle",
                "scheduler",
                "digest",
                "audit",
                "control",
            )
        },
        "flows": url + "/",
    }


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
def social_request(
    op: Literal["send", "schedule", "auto_reply", "reminder", "complete_reminder", "cancel", "revoke"],
    person_id: str | None = None,
    text: str | None = None,
    due_ms: int | None = None,
    keyword: str | None = None,
    title: str | None = None,
    job_id: str | None = None,
    rule_id: str | None = None,
    origin_id: str | None = None,
) -> dict:
    """只创建待审批预览，不执行。仅本人明确委托后用。send 传 person_id、text；schedule 再传 due_ms；
    auto_reply 再传截止 due_ms 与可选关键词，未来一次最多 24h；reminder 仅在「社交」清单创建，传 title、due_ms。
    complete_reminder 勾选原项，传原始创建请求编号 origin_id 和完整原始 title。
    每次申请都会生成新的审批编号。重复请求先用 social_receipt 核对原编号，回执不明时不要另提相同请求。
    cancel 仅传 job_id，revoke 仅传 rule_id。展示完整目标、全文、时区、时间和 approval_url，须本人打开控制页批准。"""
    from beeper_personal.social_approval import stage

    url = _portal()
    args = {
        "op": op,
        "person_id": person_id,
        "text": text,
        "due_ms": due_ms,
        "keyword": keyword,
        "title": title,
        "job_id": job_id,
        "rule_id": rule_id,
        "origin_id": origin_id,
    }
    req = stage(LOCAL, {k: v for k, v in args.items() if v is not None}, "Social")
    req["preview"].pop("target_ref", None)
    return {**req, "approval_url": url + "/control#" + req["request_id"], "approved": False}


@SERVER.tool(annotations=READ)
def social_receipt(request_id: str) -> dict:
    """用原请求编号核对状态。只有 sent、created 或 completed 等最终回执表示成功。未知时严禁补发。"""
    from beeper_personal.social_approval import inspect

    info = inspect(LOCAL, request_id)
    info.pop("preview", None)
    return info


if __name__ == "__main__":
    os.umask(0o077)
    SERVER.run(transport="stdio")
