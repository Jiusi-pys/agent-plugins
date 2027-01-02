"""One frozen daily WeChat summary and explicit, one-shot owner feedback.

The summary uses local metadata, never a model or the Beeper API. No MCP or
HTTP caller can supply feedback. Only the private Social gateway can attest a
command against a delivered Telegram post. Network I/O runs outside SQLite locks.
"""

import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from . import apple_actions, social_buffer, social_grants, social_poll
from .followup_rules import ZONE
from .followup_store import EVENTS, connect, milliseconds
from .wechat_listener import transaction

LOG = logging.getLogger(__name__)
DAY = 86_400_000
LABELS = {
    "game": "游戏邀约",
    "meal": "聚餐",
    "meeting": "见面",
    "material": "资料交付",
    "errand": "委托",
    "check_in": "报平安",
    "question": "提问",
    "other": "事项",
}
MODES = ("off", "local", "telegram")
TOTALS = ("contacts", "inbound", "outbound", "replied", "pending", "apple_created", "apple_completed")
INSTRUCTIONS = (
    "收到晚报后 24 小时内，本人在原 Social 私聊单独发送 "
    "「社交提醒 晚报日期/编号 提醒日期 HH:MM」（日期 YYYY-MM-DD，北京时间）。"
    "仅处理仍未解决且无已有提醒的事项。请在 /digest 核对「社交」清单回执。"
)


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS social_digest_reports(
        day TEXT PRIMARY KEY, generated_ms INTEGER NOT NULL, mode TEXT NOT NULL,
        state TEXT NOT NULL, payload TEXT NOT NULL CHECK(json_valid(payload)),
        sent_ms INTEGER, mirrored INTEGER NOT NULL DEFAULT 0,
        attempted_ms INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 1)""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_digest_feedback(
        source INTEGER PRIMARY KEY REFERENCES social_inputs(msg_pk),
        day TEXT NOT NULL REFERENCES social_digest_reports(day), number INTEGER NOT NULL,
        issued_ms INTEGER NOT NULL, due_ms INTEGER NOT NULL, request_id TEXT UNIQUE NOT NULL,
        status TEXT NOT NULL, updated_ms INTEGER NOT NULL, UNIQUE(day,number))""")
    db.execute("""CREATE INDEX IF NOT EXISTS social_digest_stamp ON social_inputs(ts)
        WHERE valid=1""")


def _installed(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()


def _settings(db):
    if _installed(db, "meta"):
        row = db.execute("SELECT value FROM meta WHERE key='social_digest'").fetchone()
        if row:
            return json.loads(row[0])
    return {"mode": "off", "hour": 22, "since_ms": 0}


def configure(db, now, mode="local", hour=22):
    """Local administration only. Keep the consent boundary stable on redeployment."""
    if mode not in MODES or type(hour) is not int or not 0 <= hour <= 23:
        raise ValueError("晚报需选择 off、local 或 telegram 及 0–23 点")
    ensure(db)
    old = _settings(db)
    if old["mode"] != mode or old["hour"] != hour:
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES ('social_digest',?)",
            (json.dumps({"mode": mode, "hour": hour, "since_ms": now}),),
        )


def _date(now):
    return datetime.fromtimestamp(now / 1000, ZONE).date()


def _start(day, hour=0):
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=ZONE).timestamp() * 1000)


def _scope(row):
    return tuple(row[k] for k in (*social_grants.SCOPE, "bound_ms"))


def _effect_status(row):
    if row["receipt"] == "created":
        return "reminded"
    if row["state"] in ("apple_pending", "apple_sent"):
        return "requested"
    if row["receipt"] in ("unknown", "dispatched") or row["state"] == "unknown":
        return "review"
    return "open"


def _feedback_status(ref):
    return "review" if ref["status"] == "failed" else ref["status"]


def _snapshot(db, start, end):
    """Count manual messages once. Merge multiple representations of the same source."""
    totals = dict.fromkeys(TOTALS, 0)
    items = {}
    if not _installed(db, "social_inputs"):
        return {"counts": totals, "items": []}
    # Recheck identity, muted tags and exclusions, including changes since ingestion.
    peers = {_scope(p): p for p in social_grants._targets(db)}
    latest, received, answered, sources = {}, set(), set(), {}
    for r in db.execute(
        """SELECT i.* FROM social_inputs i JOIN messages m USING(msg_pk)
            WHERE i.valid=1 AND i.ts BETWEEN ? AND ? AND m.deleted=0
            AND m.edited_at IS NULL ORDER BY i.ts,i.msg_pk""",
        (start, end),
    ):
        key = _scope(r)
        if key not in peers:
            continue
        sources[r["msg_pk"]] = key
        latest[key] = r
        if r["direction"] == "peer":
            received.add(key)
            totals["inbound"] += 1
        else:
            totals["outbound"] += 1
            if key in received:
                answered.add(key)
    people = {key[0] for key in latest}
    totals["contacts"] = len(people)
    totals["replied"] = len(answered)
    roles = Counter(social_buffer.mode(db, person) for person in people)
    close = roles["close"] + roles["important"] + roles["family"]
    topics = Counter()
    statuses, windows, events = {}, {}, {}
    for row in db.execute(
        """SELECT e.source_pk,e.state,e.window_id,e.event_id,e.capability,j.receipt,j.receipt_ms,
            i.person_id,i.account_id,i.chat_id,i.bound_ms
            FROM social_effects e JOIN social_apple_jobs j ON j.effect_id=e.id
            JOIN social_inputs i ON i.msg_pk=e.source_pk
            WHERE i.valid=1 AND (j.receipt_ms BETWEEN ? AND ? OR e.updated_ms>=? OR i.ts>=?)""",
        (start, end, start, start),
    ):
        if _scope(row) not in peers:
            continue
        receipt = row["receipt"]
        if receipt in ("created", "completed") and start <= (row["receipt_ms"] or 0) <= end:
            totals["apple_" + receipt] += 1
        if row["capability"].endswith(".create"):
            if row["event_id"] is not None:
                events[row["event_id"]] = _effect_status(row)
            statuses[row["source_pk"]] = _effect_status(row)
            if row["window_id"] is not None:
                windows[row["window_id"]] = _effect_status(row)

    def add(pk, kind, label, stamp, revision=0, status="open"):
        scope = sources[pk]
        peer = peers[scope]
        alias = (
            "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9 ·]", peer["alias"]))[:24].strip()
            or "已绑定联系人"
        )
        title = f"查看{alias}的微信" if kind == "reply" else f"跟进{alias}的{label}"
        if status == "open":
            status = items[pk]["status"] if pk in items else statuses.get(pk, "open")
        identity = [*scope, peer["sender_id"], peer["alias"]]
        items[pk] = {
            "source": pk,
            "kind": kind,
            "title": title,
            "last_ms": stamp,
            "status": status,
            "revision": revision,
            "due_ms": None,
            "identity": hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
        }

    has_feedback = _installed(db, "social_digest_feedback")
    for scope, r in latest.items():
        if r["direction"] != "peer":
            continue
        status = "open"
        window = db.execute(
            """SELECT id,grant_id FROM social_windows WHERE person_id=? AND account_id=?
            AND chat_id=? AND bound_ms=? AND state IN ('open','notified')""",
            scope,
        ).fetchone()
        if window and social_grants.apple_binding(db, window["grant_id"]):
            status = windows.get(window["id"], "requested")
        elif r["dirty"] and social_grants.apple_binding(db, r["watch_id"]):
            status = "requested"
        elif social_buffer.has_unfinished(db, scope[0], -1):
            status = "review"
        previous = social_buffer.open_reply(db, scope[0], end) if has_feedback else None
        add(r["msg_pk"], "reply", "", r["ts"], status=status)
        if previous:
            items[r["msg_pk"]].update(status=previous["status"], due_ms=previous["due_ms"])

    for e in db.execute(
        """SELECT e.* FROM social_events e JOIN social_inputs i ON i.msg_pk=e.origin
            JOIN messages m ON m.msg_pk=i.msg_pk
            WHERE e.last_ts BETWEEN ? AND ? AND i.valid=1 AND m.deleted=0 AND m.edited_at IS NULL
            AND (i.person_id,i.account_id,i.chat_id,i.bound_ms)=(e.person_id,e.account_id,e.chat_id,e.bound_ms)
            AND e.phase NOT IN ('review','mention','expired') ORDER BY e.id""",
        (start, end),
    ):
        if _scope(e) not in peers:
            continue
        # An invitation from yesterday may have been accepted or revised today.
        sources[e["origin"]] = _scope(e)
        label = LABELS.get(e["kind"], "事项")
        topics[label] += 1
        when = e["due_ms"] or e["proposed_ms"]
        if e["phase"] in ("requested", "proposed", "accepted", "tentative", "reschedule") and (
            when is None or when > end
        ):
            add(e["origin"], "event", label, e["last_ts"], e["revision"], events.get(e["id"], "open"))

    seen_tasks = set()
    for f in db.execute(
        """SELECT f.*,fm.msg_pk,i.ts FROM followups f JOIN followup_messages fm
        USING(followup_id) JOIN social_inputs i USING(msg_pk) WHERE f.state='pending'
        AND fm.role='source' AND f.kind='task' AND i.valid=1 AND i.ts BETWEEN ? AND ?
        ORDER BY i.ts DESC,i.msg_pk DESC""",
        (start, end),
    ):
        if (
            f["msg_pk"] in sources
            and sources[f["msg_pk"]][:3] == tuple(f[k] for k in social_grants.SCOPE)
            and f["followup_id"] not in seen_tasks
        ):
            seen_tasks.add(f["followup_id"])
            add(f["msg_pk"], "task", EVENTS.get(f["event_id"], "事项"), f["ts"], f["revision"])

    if has_feedback:
        for f in db.execute(
            """SELECT f.*,i.person_id,i.account_id,i.chat_id,i.bound_ms
            FROM social_digest_feedback f JOIN social_inputs i ON i.msg_pk=f.source
            WHERE f.updated_ms>=? OR i.ts>=?""",
            (start, start),
        ):
            if _scope(f) not in peers:
                continue
            if f["status"] == "reminded" and start <= f["updated_ms"] <= end:
                totals["apple_created"] += 1
            if f["source"] in items:
                items[f["source"]].update(status=_feedback_status(f), due_ms=f["due_ms"])

    if _installed(db, "social_evening_plans"):
        for plan in db.execute(
            """SELECT person_id,account_id,chat_id,bound_ms
             FROM social_evening_plans WHERE state='reminded' AND updated_ms BETWEEN ? AND ?""",
            (start, end),
        ):
            if _scope(plan) in peers:
                totals["apple_created"] += 1
    ordered = sorted(items.values(), key=lambda i: (i["last_ms"], i["source"]), reverse=True)
    totals["pending"] = len(ordered)
    return {
        "counts": totals,
        "close": close,
        "leaders": roles["leader"],
        "topics": dict(topics),
        "items": [dict(i, number=n) for n, i in enumerate(ordered, 1)],
    }


def _match(current, item):
    candidate = current.get(item["source"])
    if candidate and all(
        candidate[k] == item[k] for k in ("identity", "kind", "title", "revision", "last_ms")
    ):
        return candidate


def overview(db, day=None, *, private=False, now_ms=None):
    """The report numbers are immutable. Re-evaluate only the status for an owner looking back."""
    now = milliseconds() if now_ms is None else now_ms
    today = _date(now)
    when = today if day is None else date.fromisoformat(day)
    if when > today or day is not None and when.isoformat() != day:
        raise ValueError("请选择今天或以前的 YYYY-MM-DD 日期")
    settings = _settings(db)
    mode = settings["mode"]
    row = None
    if _installed(db, "social_digest_reports"):
        row = db.execute(
            "SELECT * FROM social_digest_reports WHERE day=?", (when.isoformat(),)
        ).fetchone()
    start = _start(when)
    through = row["generated_ms"] if row else min(start + DAY - 1, now)
    payload = json.loads(row["payload"]) if row else _snapshot(db, start, through)
    items = []
    if row and payload["items"]:
        current = {i["source"]: i for i in _snapshot(db, start, min(now, start + 2 * DAY - 1))["items"]}
        feedback = {
            r["number"]: r
            for r in db.execute("SELECT * FROM social_digest_feedback WHERE day=?", (row["day"],))
        }
        for item in payload["items"]:
            live = _match(current, item)
            ref = feedback.get(item["number"])
            if ref:
                item.update(status=_feedback_status(ref), due_ms=ref["due_ms"])
            else:
                item.update(status=live["status"] if live else "handled")
    for i in payload["items"]:
        entry = {key: i[key] for key in ("number", "kind", "last_ms", "status", "due_ms")}
        if private:
            entry["title"] = i["title"]
        items.append(entry)
    return {
        "enabled": mode != "off",
        "mode": mode,
        "hour": settings["hour"],
        "timezone": "Asia/Shanghai",
        "day": when.isoformat(),
        "state": row["state"] if row else "preview",
        "mirrored": bool(row and row["mirrored"]),
        "generated_ms": row["generated_ms"] if row else None,
        "through_ms": through,
        "counts": payload["counts"],
        "items": items,
        "instructions": INSTRUCTIONS if mode == "telegram" else "本地查看，未开启私聊反馈。",
    }


def _report(day, payload):
    totals = payload["counts"]
    lines = [
        f"微信社交晚报 · {day}",
        "与 {contacts} 人联系，收到 {inbound} 条，发出 {outbound} 条，回复了 {replied} 个私聊。".format(
            **totals
        ),
        "Apple「社交」新增 {apple_created} 项，完成 {apple_completed} 项。".format(**totals),
    ]
    if totals["contacts"]:
        close = payload.get("close", 0)
        leaders = payload.get("leaders", 0)
        lines.append(
            f"家人、伴侣或重要朋友 {close} 人，同学或一般朋友 {totals['contacts'] - close - leaders} 人，领导 {leaders} 人。"
        )
    if "evening" in payload:
        lines.append(f"本地计划候选 {payload['evening']} 项，增量核对中。请在控制页逐项选择并确认时间。")
    if topics := payload.get("topics"):
        lines.append(
            "已识别的交流主题 · " + "、".join(f"{label} {count} 件" for label, count in topics.items())
        )
    if totals["pending"]:
        lines.append(f"待跟进 {totals['pending']} 项")
        for i in payload["items"][:40]:
            stamp = datetime.fromtimestamp(i["last_ms"] / 1000, ZONE).strftime("%H:%M")
            label = {"review": " · 需核对", "requested": " · 已排队", "reminded": " · 已提醒"}.get(
                i["status"], ""
            )
            lines.append(f"{i['number']}. {stamp} {i['title']}{label}")
        if totals["pending"] > 40:
            lines.append("其余编号请查看 /digest。")
        lines.append(INSTRUCTIONS)
    else:
        if not payload.get("evening"):
            lines.append("截至晚报生成时没有待跟进事项。")
    return {"report_id": "digest:" + day, "text": "\n".join(lines)}


def _prepare(db, now, settings):
    today = _date(now)
    day = today.isoformat()
    at = _start(today, settings["hour"])
    if now < at or settings["since_ms"] > at:
        return
    prior = db.execute(
        "SELECT state,attempts,attempted_ms FROM social_digest_reports WHERE day=?", (day,)
    ).fetchone()
    if prior and (
        prior["state"] != "unavailable"
        or prior["attempts"] >= 3
        or now - prior["attempted_ms"] < 300_000
        or settings["mode"] != "telegram"
    ):
        return
    with transaction(db):
        if _settings(db) != settings:
            return
        mode = settings["mode"]
        state = "sending" if mode == "telegram" else "local"
        payload = _snapshot(db, _start(today), now)
        if social_buffer.role_enabled(db) and _installed(db, "social_evening_plans"):
            from . import social_evening

            payload["evening"] = sum(
                p["state"] == "open" for p in social_evening.overview(db, day, now_ms=now)["plans"]
            )
        changed = db.execute(
            """INSERT INTO social_digest_reports(day,generated_ms,mode,state,payload,attempted_ms)
             VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET state=excluded.state,
             attempted_ms=excluded.attempted_ms,attempts=attempts+1,payload=excluded.payload,
             generated_ms=excluded.generated_ms WHERE state='unavailable' AND mode='telegram'
             AND excluded.mode='telegram' AND attempts<3 AND attempted_ms<=?""",
            (day, now, mode, state, json.dumps(payload, ensure_ascii=False), now, now - 300_000),
        )
        if changed.rowcount and mode == "telegram":
            return _report(day, payload)


def _deliver(db, payload, clock, send):
    from .social_triage import _send

    state, mirrored = "unknown", False
    try:
        result = (send or _send)(payload)
        if result.get("ok") is True and result["status"] in ("sent", "duplicate"):
            state, mirrored = "sent", result.get("mirrored") is True
        elif result.get("status") in ("disabled", "unavailable"):
            # The bridge reports these only before claiming the Telegram post.
            state = "unavailable"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        pass  # An ambiguous send is never retried.
    with transaction(db):
        db.execute(
            """UPDATE social_digest_reports SET state=?,sent_ms=?,mirrored=?
             WHERE day=? AND state='sending'""",
            (state, clock() if state == "sent" else None, int(mirrored), payload["report_id"][7:]),
        )


def _feedback(now):
    from .social_triage import SCRIPTS

    # Cheap negative filter only. Never authorize activity from this query.
    state = SCRIPTS.parent / "state.db"
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=1)) as reader:
        if not reader.execute(
            """SELECT 1 FROM messages m JOIN sessions s ON s.id=m.session_id
                WHERE m.id>(SELECT max(id)-128 FROM messages) AND m.active=1
                AND m.role='user' AND m.timestamp>? AND s.source='telegram' AND s.profile_name='social'
                AND s.chat_type='dm' AND s.user_id=s.chat_id AND s.archived=0 AND s.ended_at IS NULL
                AND trim(m.content) LIKE '社交提醒 %' LIMIT 1""",
            ((now - 600_000) / 1000,),
        ).fetchone():
            return []
    out = subprocess.run(
        ["/usr/bin/python3", "-IB", str(SCRIPTS / "social_report.py"), "--digest-feedback"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=SCRIPTS,
        env={
            "HOME": str(Path.home()),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "SOCIAL_REPORT_ENABLED": "1",
        },
        timeout=20,
        check=True,
    )
    if len(out.stdout) > 16_384:
        return []
    body = json.loads(out.stdout)
    if isinstance(body, dict) and body.get("ok") is True and body.get("status") == "verified":
        rows = body.get("commands")
        if isinstance(rows, list) and len(rows) <= 64:
            return rows
    return []


def _status(db, request, state, now):
    projected = {
        "created": "reminded",
        "dispatched": "requested",
        "pending": "requested",
        "failed": "failed",
        "unavailable": "failed",
        "expired": "failed",
        "invalid": "failed",
    }.get(state, "review")
    with transaction(db):
        db.execute(
            """UPDATE social_digest_feedback SET status=?,updated_ms=?
            WHERE request_id=? AND status='requested' AND status<>?""",
            (projected, now, request, projected),
        )


def _sync(db, data, now):
    for row in db.execute("""SELECT request_id,updated_ms FROM social_digest_feedback
            WHERE status='requested'""").fetchall():
        status = apple_actions.reminder_status(data, row["request_id"])["status"]
        if status == "not_found" and now - row["updated_ms"] < 120_000:
            continue
        _status(db, row["request_id"], status, now)


def _confirmed(db, item, issued, now):
    """A one-shot owner instruction still needs up-to-date evidence before handoff."""
    source = db.execute(
        "SELECT person_id,account_id,chat_id FROM social_inputs WHERE msg_pk=? AND valid=1",
        (item["source"],),
    ).fetchone()
    if not source:
        return False
    person, account, chat = source
    if item["kind"] == "reply" and (
        social_buffer.has_unfinished(db, person, -1)
        or db.execute(
            """SELECT 1 FROM social_windows w JOIN social_apple_grants a ON a.grant_id=w.grant_id
                WHERE w.person_id=? AND w.state IN ('open','notified')""",
            (person,),
        ).fetchone()
    ):
        return False
    if not social_buffer.enabled(db):
        return not db.execute(
            "SELECT 1 FROM social_poll_pending WHERE account_id=? AND chat_id=?", (account, chat)
        ).fetchone()
    # A single fresh head check of this chat, never a sweep of the contact list.
    # fresh() rejects both unresolved ingress and outstanding WebSocket hints.
    if not social_poll.fresh(db, account, chat, issued, now):
        social_poll.request(db, account, chat, now)
        return False
    return not db.execute(
        """SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=? AND
              (dirty=1 OR (valid=1 AND state IN ('buffered','queued','running'))) LIMIT 1""",
        (account, chat),
    ).fetchone()


def _apply(db, data, command, clock):
    if not isinstance(command, dict) or set(command) != {"day", "number", "issued_ms", "due_ms"}:
        return
    day, number, issued, due = (command[k] for k in ("day", "number", "issued_ms", "due_ms"))
    now = clock()
    if (
        not isinstance(day, str)
        or any(type(n) is not int for n in (number, issued, due))
        or not 0 < number <= 99999
        or not 0 <= now - issued <= 600_000
        or not now < due < 253402214399000
    ):
        return
    with transaction(db):
        settings = _settings(db)
        report = db.execute(
            """SELECT * FROM social_digest_reports WHERE day=?
             AND mode='telegram' AND state='sent'""",
            (day,),
        ).fetchone()
        if (
            settings["mode"] != "telegram"
            or not report
            or settings["since_ms"] > report["generated_ms"]
            or not 0 < issued - report["sent_ms"] <= DAY
            or db.execute(
                "SELECT 1 FROM social_digest_feedback WHERE day=? AND number=?", (day, number)
            ).fetchone()
        ):
            return
        frozen = json.loads(report["payload"])["items"]
        if number > len(frozen) or frozen[number - 1]["status"] != "open":
            return
        original = frozen[number - 1]
        current = _snapshot(db, _start(date.fromisoformat(day)), now)
        item = _match({i["source"]: i for i in current["items"]}, original)
        if not item or item["status"] != "open" or not _confirmed(db, item, issued, now):
            return
        bridge = apple_actions.apple_status(data)
        if not bridge["ready"] or not bridge["social_writable"] or not bridge["binding"]:
            return
        request = hashlib.sha256(f"digest-v1/{day}/{number}/{due}".encode()).hexdigest()[:32]
        if not db.execute(
            """INSERT INTO social_digest_feedback
             (source,day,number,issued_ms,due_ms,request_id,status,updated_ms)
             VALUES (?,?,?,?,?,?,'requested',?) ON CONFLICT DO NOTHING""",
            (item["source"], day, number, issued, due, request, now),
        ).rowcount:
            return
    result = apple_actions.create_reminder(
        data, request_id=request, binding=bridge["binding"], title=item["title"], due_ms=due
    )
    _status(db, request, result["status"], clock())


def run_due(db, data, *, clock=milliseconds, send=None, read=None):
    """One local tick. Off and local-only modes never inspect a Telegram transcript."""
    now = clock()
    settings = _settings(db)
    if settings["mode"] == "off":
        return
    if db.execute(
        "SELECT 1 FROM social_digest_reports WHERE state='sending' AND attempted_ms<?", (now - 120_000,)
    ).fetchone():
        with transaction(db):
            db.execute(
                "UPDATE social_digest_reports SET state='unknown' WHERE state='sending' AND attempted_ms<?",
                (now - 120_000,),
            )
    if payload := _prepare(db, now, settings):
        _deliver(db, payload, clock, send)
    if settings["mode"] != "telegram" or _settings(db) != settings:
        return
    _sync(db, data, clock())
    if not db.execute(
        """SELECT 1 FROM social_digest_reports r WHERE state='sent' AND sent_ms>?
        AND generated_ms>=? AND EXISTS(SELECT 1 FROM json_each(r.payload,'$.items') i
        WHERE json_extract(i.value,'$.status')='open' AND NOT EXISTS (
            SELECT 1 FROM social_digest_feedback f WHERE f.day=r.day
            AND f.number=json_extract(i.value,'$.number')))""",
        (clock() - DAY, settings["since_ms"]),
    ).fetchone():
        return
    for command in (read or _feedback)(clock()):
        _apply(db, data, command, clock)


def serve(data, config):
    from . import social_evening

    stop = threading.Event()
    try:
        with connect(data / "archive.sqlite3", write=True) as db:
            started = False
            while "WeChat" in (config / "networks").read_text().splitlines():
                try:
                    if not started and social_buffer.role_enabled(db):
                        for actions in (False, True):
                            threading.Thread(
                                target=social_evening.worker,
                                args=(data, config, stop),
                                kwargs={"actions": actions},
                                daemon=True,
                            ).start()
                        started = True
                    run_due(db, data)
                except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
                    LOG.warning("Social digest check unavailable. See the local digest status.")
                time.sleep(30)
    finally:
        stop.set()
