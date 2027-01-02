"""WeChat flow projections, shared by the tailnet console and the private snapshot."""

import time
from collections import defaultdict

from . import social_buffer, social_grants
from .followup_rules import RELATIONS, resolve_intake
from .followup_store import EVENTS, connect
from .social_triage import ROUTES, overview

INTERNAL = {
    "commitment": "确认承诺",
    "reply_seen": "本人已回复",
    "still_pending": "到期仍待处理",
    "phone_completed": "设备完成回传",
}
ACTIONS = {
    "reply.open": "建立待回复",
    "task.suggest_material": "建议交付资料",
    "task.suggest_arrival": "建议报平安",
    "task.suggest_errand": "建议办理请求",
    "task.open": "确认待行动",
    "task.plan": "建立本地计划",
    "reply.close": "结束待回复",
    "phone.ensure": "登记模拟提醒",
    "phone.accept": "接收完成状态",
}
HOOKS = {
    "open_reply": ("建立或合并待回复", "同一私聊保留一个待回复，后续来信合并并保留来源。"),
    "suggest_task": ("提出行动候选", "按资料、报平安或办事类型提出候选，等待确认。"),
    "open_task": ("确认待行动", "将核准的承诺转为独立行动，继续计时。"),
    "open_plan": (
        "建立本地计划",
        "从家人或伴侣的安排类来信直接建立本地计划，不写入外部日历或提醒事项。",
    ),
    "close_reply": ("核对本人回复", "核对本人出站记录后关闭对应待回复，独立行动继续保留。"),
    "ensure_reminder": ("模拟到期提醒", "复核订阅、静默和状态，仅写入本地模拟记录。"),
    "sync_completion": ("设备完成回传", "仅预留定义，未接入 Apple 勾选同步。"),
}
MODES = {"ensure_reminder": "simulated", "sync_completion": "reserved"}


def digest(db, day=None, *, private=False):
    """Only the owner control page loads raw evidence for a proposed reminder."""
    from . import social_digest

    result = social_digest.overview(db, day=day, private=private)
    if social_buffer.role_enabled(db):
        from . import social_evening

        evening = social_evening.overview(db, day=result["day"], private=private)
        keys = ("id", "role", "kind", "state", "due_ms", "last_ms")
        if private:
            keys += ("alias", "title")
        result["evening"] = {
            "day": evening["day"],
            "enabled": evening["enabled"],
            "plans": [{key: item.get(key) for key in keys} for item in evening["plans"]],
        }
    return result


def project(data):
    users, events, actions, hooks, flows = [], [], [], {}, []
    with connect(data / "archive.sqlite3") as db:
        buffered = social_buffer.enabled(db)
        roles = social_buffer.role_enabled(db)
        now = time.time_ns() // 1_000_000
        grants = defaultdict(list)
        if roles:
            for grant in social_grants.overview(db, now)["grants"]:
                if grant["state"] == "active":
                    grants[grant["person_id"]].append(
                        {
                            key: grant[key]
                            for key in ("execution", "effective_capabilities", "effective_wait_minutes")
                        }
                    )
        groups = [r[0] for r in db.execute("SELECT name FROM tags ORDER BY rowid")]
        analysis = overview(db, limit=100)
        linked = defaultdict(list)
        by_action = defaultdict(list)
        for e, a in db.execute("SELECT event_id,action_id FROM event_actions ORDER BY rowid"):
            linked[e].append(a)
            by_action[a].append(e)
        for e, matcher, delay, n in db.execute("""SELECT event_id,matcher,default_wait_ms,
                (SELECT count(*) FROM business_events b WHERE b.event_id=e.event_id)
                FROM event_defs e ORDER BY rowid"""):
            events.append(
                {
                    "event_id": e,
                    "name": EVENTS.get(e, INTERNAL.get(e, e)),
                    "matcher": matcher,
                    "internal": e not in EVENTS,
                    "default_wait_ms": delay,
                    "actions": linked[e],
                    "count": n,
                }
            )
        for a, h, n in db.execute("""SELECT action_id,handler,(SELECT count(*) FROM action_runs r
                          WHERE r.action_id=a.action_id) FROM actions a ORDER BY rowid"""):
            mode = MODES.get(h, "local" if h in HOOKS else "reserved")
            name, desc = HOOKS.get(h, (h, "未注册的处理函数"))
            actions.append(
                {
                    "action_id": a,
                    "name": ACTIONS.get(a, a),
                    "handler": h,
                    "events": by_action[a],
                    "count": n,
                    "mode": mode,
                }
            )
            item = hooks.setdefault(
                h,
                {
                    "handler": h,
                    "name": name,
                    "actions": [],
                    "description": desc,
                    "count": 0,
                    "mode": mode,
                },
            )
            item["actions"].append(a)
            item["count"] += n
        for uid, alias, muted, n in db.execute("""SELECT person_id,alias,muted,
            (SELECT count(*) FROM followups f WHERE f.person_id=p.person_id AND f.state='pending')
            FROM people p WHERE EXISTS(SELECT 1 FROM identities JOIN accounts USING(account_id)
            WHERE person_id=p.person_id AND network='WeChat') ORDER BY alias,person_id"""):
            tags = db.execute(
                """SELECT name,tag_id,muted FROM person_tags JOIN tags USING(tag_id)
                      WHERE person_id=? ORDER BY tag_id""",
                (uid,),
            ).fetchall()
            mode = resolve_intake({r[1] for r in tags})
            progress = social_buffer.progress(db, uid) if buffered else None
            if progress and progress["mode"] == "leader":
                progress["leader_allowed"] = social_buffer.leader_allowed(db, uid, now)
            silent = bool(muted or any(r[2] for r in tags))
            users.append(
                {
                    "person_id": uid,
                    "alias": alias,
                    "tags": [r[0] for r in tags],
                    "excluded": mode == "excluded",
                    "intake_mode": mode,
                    "analysis_progress": progress,
                    **({"active_rules": grants[uid]} if roles else {}),
                    "report_allowed": (
                        not buffered
                        or progress["mode"] == "close"
                        or progress.get("leader_allowed", False)
                    )
                    and mode != "excluded"
                    and not silent,
                    "relations": [r[0] for r in tags if r[1] in RELATIONS],
                    "muted": silent,
                    "pending": n,
                }
            )
        aliases = {
            u["person_id"]: u["alias"] for u in users if not roles and u["intake_mode"] == "planning"
        }
        for uid, e, a, h, delay, muted in db.execute("""SELECT person_id,event_id,action_id,handler,
                wait_ms,muted FROM resolved_subscriptions JOIN event_actions USING(event_id)
                JOIN actions USING(action_id) ORDER BY person_id,event_id,action_id"""):
            if uid in aliases and (e, a, h) in ROUTES:
                flows.append(
                    {
                        "person_id": uid,
                        "alias": aliases[uid],
                        "event_id": e,
                        "action_id": a,
                        "handler": h,
                        "wait_ms": delay,
                        "muted": bool(muted),
                    }
                )
    return {
        "users": users,
        "groups": groups,
        "buffer_enabled": buffered,
        "role_enabled": roles,
        "analysis": analysis,
        "events": events,
        "actions": actions,
        "hooks": list(hooks.values()),
        "flows": flows,
        "updated_ms": time.time_ns() // 1000000,
    }


def snapshot(data):
    """One-way, allowlisted statistics. Deliberately no names, IDs, free text or message data."""
    view = project(data)
    rows = view["users"]
    return {
        "updated_ms": view["updated_ms"],
        "bound": len(rows),
        "muted": sum(u["muted"] for u in rows),
        "pending": sum(u["pending"] for u in rows),
        "flows": len(view["flows"]),
        "tags": {
            tag: sum(tag in u["tags"] for u in rows)
            for tag in (
                "同学",
                "一般朋友",
                "特别好友",
                "领导",
                "家人",
                "伴侣",
                "商家",
                "陌生人",
                "课程小组",
                "共同安排",
                "静默",
            )
        },
        "paths": {e: sum(f["event_id"] == e for f in view["flows"]) for e in EVENTS},
        "subscriptions": {
            e: len({f["person_id"] for f in view["flows"] if f["event_id"] == e}) for e in EVENTS
        },
        "events": {
            r["event_id"]: r["count"] for r in view["events"] if r["event_id"] in EVENTS | INTERNAL
        },
        "actions": {r["action_id"]: r["count"] for r in view["actions"] if r["action_id"] in ACTIONS},
        "hooks": {r["handler"]: r["count"] for r in view["hooks"] if r["handler"] in HOOKS},
    }
