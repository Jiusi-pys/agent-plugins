"""Batch private-chat proposals. Model inference has no authority to submit an action.

Only immutable message references and short proposal labels persist. Each real
operation needs a fresh, individually confirmed owner preview, evidence recheck
and a live, pinned Social list. No prompt, Telegram text or MCP call can approve.
"""

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import subprocess
from datetime import date, datetime, timedelta

from . import apple_actions, social_buffer, social_context, social_grants, social_poll
from .followup_rules import ZONE
from .followup_store import connect, milliseconds
from .wechat_listener import transaction

LOG = logging.getLogger(__name__)
KINDS = ("game", "meal", "meeting", "material", "errand", "check_in", "other")
ROLES = ("family", "important")
SCOPE = ("person_id", "account_id", "chat_id", "bound_ms", "role")
WHERE = "person_id=? AND account_id=? AND chat_id=? AND bound_ms=? AND role=?"
LEASE = 120_000
TTL = 600_000


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS social_evening_inputs(
        msg_pk INTEGER PRIMARY KEY REFERENCES social_inputs,day TEXT NOT NULL,
        state TEXT NOT NULL,lease_ms INTEGER NOT NULL,attempts INTEGER NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS evening_leases ON social_evening_inputs(lease_ms)
                      WHERE state='running'""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_evening_plans(
        id INTEGER PRIMARY KEY,day TEXT NOT NULL,person_id TEXT NOT NULL,
        account_id TEXT NOT NULL,chat_id TEXT NOT NULL,bound_ms INTEGER NOT NULL,role TEXT NOT NULL,
        kind TEXT NOT NULL,topic TEXT NOT NULL,evidence TEXT NOT NULL CHECK(json_valid(evidence)),
        last_ms INTEGER NOT NULL,due_ms INTEGER,state TEXT NOT NULL,updated_ms INTEGER NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1, approved_ms INTEGER,expires_ms INTEGER,
        request_id TEXT UNIQUE,binding TEXT,approved_title TEXT,head_pk INTEGER)""")
    db.execute("""CREATE INDEX IF NOT EXISTS evening_day ON social_evening_plans(day,person_id,state)""")
    db.execute("""CREATE INDEX IF NOT EXISTS evening_state ON social_evening_plans(state,updated_ms)""")
    db.execute("""CREATE TABLE IF NOT EXISTS social_evening_previews(
        token_hash TEXT PRIMARY KEY,plan_id INTEGER NOT NULL REFERENCES social_evening_plans,
        revision INTEGER NOT NULL,binding TEXT NOT NULL,title TEXT NOT NULL,due_ms INTEGER NOT NULL,
        expires_ms INTEGER NOT NULL,head_pk INTEGER NOT NULL)""")


def _enabled(db):
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='social_evening_plans' AND type='table'"
        ).fetchone()
        and social_buffer.role_enabled(db)
    )


def _since(db):
    return int(db.execute("SELECT value FROM meta WHERE key='role_policy_since'").fetchone()[0])


def _scope(row):
    return tuple(row[k] for k in SCOPE)


def _target(db, scope):
    person, account, chat, bound, role = scope
    if role not in ROLES or social_buffer.role(db, person) != role:
        return None
    target = next(social_grants._targets(db, (person, account, chat)), None)
    if target and target["bound_ms"] == bound:
        return target


def _clock(now):
    return datetime.fromtimestamp(now / 1000, ZONE)


def _period(now):
    # Yesterday's post-22:00 messages belong to tonight's review. Finalize at
    # 22:00 with just the unseen delta. Resume unfinished work after restarts.
    current = _clock(now)
    end = current.replace(hour=22, minute=0, second=0, microsecond=0)
    if current < end - timedelta(minutes=10):
        end -= timedelta(days=1)
    return (
        end.date().isoformat(),
        int((end - timedelta(days=1)).timestamp() * 1000) + 1,
        int((end if current >= end else end - timedelta(minutes=10)).timestamp() * 1000),
    )


def _text(db, pk, scope, target, since):
    m = db.execute(
        """SELECT i.*,r.role,m.kind,m.text,m.sender_id,m.is_sender
        FROM social_inputs i JOIN messages m USING(msg_pk) JOIN social_role_inputs r USING(msg_pk)
        WHERE i.msg_pk=? AND i.valid=1 AND i.ts>=? AND i.ts=m.ts AND m.account_id=i.account_id
          AND m.chat_id=i.chat_id AND m.deleted=0 AND m.edited_at IS NULL AND m.kind='TEXT'""",
        (pk, since),
    ).fetchone()
    if (
        not m
        or _scope(m) != scope
        or m["direction"] not in ("owner", "peer")
        or (m["direction"] == "owner" and m["is_sender"] != 1)
        or (m["direction"] == "peer" and (m["is_sender"] != 0 or m["sender_id"] != target["sender_id"]))
    ):
        return None
    text = social_context._body(m["kind"], m["text"])
    if text:
        return {"ts": m["ts"], "direction": m["direction"], "text": text}


def _live(db, p):
    scope = _scope(p)
    target = _target(db, scope)
    if not target:
        return None
    since = _since(db)
    evidence = [_text(db, pk, scope, target, since) for pk in json.loads(p["evidence"])]
    if not evidence or not all(evidence):
        return None
    alias = "".join(re.findall(r"[一-鿿A-Za-z0-9 ·]", target["alias"]))[:24].strip() or "已绑定联系人"
    return {"alias": alias, "title": f"{alias} · {p['topic']}", "evidence": evidence}


def overview(db, day=None, *, now_ms=None, private=False):
    today = _clock(milliseconds() if now_ms is None else now_ms).date()
    selected = today if day is None else date.fromisoformat(day)
    if selected > today or (day is not None and day != selected.isoformat()):
        raise ValueError("请选择今天或以前的 YYYY-MM-DD 日期")
    out = {"day": selected.isoformat(), "enabled": _enabled(db), "plans": []}
    if not out["enabled"]:
        return out
    for p in db.execute(
        """SELECT * FROM social_evening_plans WHERE day=?
        ORDER BY last_ms DESC,id DESC""",
        (out["day"],),
    ):
        valid = _live(db, p)
        row = {k: p[k] for k in ("id", "role", "kind", "last_ms", "due_ms", "state")}
        if not valid and p["state"] in ("open", "approved"):
            row["state"] = "withdrawn"
        if private:
            row.update(valid or {"alias": "", "title": "来源已失效", "evidence": []})
        out["plans"].append(row)
    return out


def _wire(rows, prior):
    messages = []
    for n, (_, m, new) in enumerate(rows, 1):
        messages.append(
            {
                "n": n,
                "direction": m["direction"],
                "text": m["text"],
                "new": new,
                "local_time": _clock(m["ts"]).isoformat(),
                "clock_ms": social_context._clock(m),
            }
        )
    return {
        "messages": messages,
        "open_plans": [
            {"ref": n, "kind": p["kind"], "topic": p["topic"], "due_ms": p["due_ms"]}
            for n, p in enumerate(prior, 1)
        ],
    }


def _pending(db, now, limit):
    _day, start, end = _period(now)
    since = _since(db)
    start = max(start, since)
    if start > end:
        return
    # Lease a slice for one conversation only. Never mix identities into a prompt.
    return db.execute(
        """SELECT i.*,r.role FROM social_inputs i JOIN social_role_inputs r USING(msg_pk)
        LEFT JOIN social_evening_inputs e USING(msg_pk)
        WHERE i.valid=1 AND i.ts BETWEEN ? AND ? AND r.role IN ('family','important')
        AND (e.msg_pk IS NULL OR (e.state='running' AND e.lease_ms<=? AND e.attempts<3))
        AND NOT EXISTS(SELECT 1 FROM social_ingress g WHERE g.account_id=i.account_id AND g.chat_id=i.chat_id)
        AND NOT EXISTS(SELECT 1 FROM social_poll_pending h WHERE h.account_id=i.account_id AND h.chat_id=i.chat_id)
        AND NOT EXISTS(SELECT 1 FROM social_evening_inputs u JOIN social_inputs x USING(msg_pk)
                WHERE u.state='running' AND u.lease_ms>? AND x.account_id=i.account_id AND x.chat_id=i.chat_id)
        ORDER BY i.ts,i.msg_pk LIMIT ?""",
        (start, end, now, now, limit),
    ).fetchall()


def _claim(db, now):
    day = _period(now)[0]
    since = _since(db)
    candidates = _pending(db, now, 512)
    if not candidates:
        return
    scope = target = None
    rows = []
    size = 0
    for r in candidates:
        key = _scope(r)
        if scope and key != scope:
            continue
        if not scope:
            target = _target(db, key)
        pk = r["msg_pk"]
        m = target and _text(db, pk, key, target, since)
        if m:
            cost = len(json.dumps(m["text"], ensure_ascii=False).encode()) + 200
            if size + cost > 44000 or len(rows) >= 56:
                break
            size += cost
            rows.append((pk, m, True))
            scope = key
        db.execute(
            """INSERT INTO social_evening_inputs VALUES(?,?,?,?,1)
             ON CONFLICT(msg_pk) DO UPDATE SET state=excluded.state,lease_ms=excluded.lease_ms,
             attempts=attempts+1""",
            (pk, day, "running" if m else "ignored", now + LEASE),
        )
    if not rows:
        return
    # A little verified history disambiguates the 22:00 delta and split batches.
    context = []
    for prev in db.execute(
        """SELECT i.msg_pk FROM social_inputs i JOIN social_evening_inputs e USING(msg_pk)
            WHERE e.day=? AND e.state='done' AND i.person_id=? AND i.account_id=? AND i.chat_id=?
              AND i.bound_ms=? AND i.ts<=? ORDER BY i.ts DESC,i.msg_pk DESC LIMIT 8""",
        (day, *scope[:4], rows[0][1]["ts"]),
    ):
        m = _text(db, prev[0], scope, target, since)
        if m:
            size += len(json.dumps(m["text"], ensure_ascii=False).encode()) + 200
            if size > 50000:
                break
            context.append((prev[0], m, False))
    rows = context[::-1] + rows
    prior = [
        p
        for p in db.execute(
            f"""SELECT * FROM social_evening_plans WHERE {WHERE}
            AND day=? AND state='open' ORDER BY last_ms DESC,id DESC LIMIT 32""",
            (*scope, day),
        )
        if _live(db, p)
    ]
    return day, scope, rows, prior, _wire(rows, prior), now + LEASE


def _validate(payload, result):
    if (
        type(result) is not dict
        or set(result) != {"plans"}
        or type(result["plans"]) is not list
        or len(result["plans"]) > 12
    ):
        raise ValueError
    msgs, known = payload["messages"], payload["open_plans"]
    refs = set()
    for p in result["plans"]:
        if type(p) is not dict or set(p) != {"kind", "topic", "evidence", "due_ms", "ref", "state"}:
            raise ValueError
        ev, ref, due = p["evidence"], p["ref"], p["due_ms"]
        if (
            p["kind"] not in KINDS
            or p["state"] not in ("open", "cancelled")
            or type(p["topic"]) is not str
            or not re.fullmatch(r"[一-鿿A-Za-z0-9 ]{2,28}", p["topic"])
            or not re.search(r"[一-鿿]", p["topic"])
            or not social_context._body("TEXT", p["topic"])
            or re.search(r"[0-9]{6,}", p["topic"])
            or p["topic"].strip() != p["topic"]
            or type(ev) is not list
            or not 1 <= len(ev) <= 12
            or any(type(n) is not int or not 1 <= n <= len(msgs) for n in ev)
            or len(set(ev)) != len(ev)
            or not any(msgs[n - 1]["new"] for n in ev)
            or (ref is None and p["state"] != "open")
            or (
                ref is not None
                and (
                    type(ref) is not int
                    or not 1 <= ref <= len(known)
                    or ref in refs
                    or known[ref - 1]["kind"] != p["kind"]
                )
            )
            or (
                due is not None
                and (type(due) is not int or due not in {msgs[n - 1]["clock_ms"] for n in ev})
            )
        ):
            raise ValueError
        refs.add(ref)
    return result["plans"]


def _save(db, job, proposals, now):
    day, scope, rows, prior, _payload, lease = job
    target = _target(db, scope)
    since = _since(db)
    if not target or now > lease:
        return False
    for pk, m, new in rows:
        if m != _text(db, pk, scope, target, since) or (
            new
            and not db.execute(
                "SELECT 1 FROM social_evening_inputs WHERE msg_pk=? AND state='running' AND lease_ms=?",
                (pk, lease),
            ).fetchone()
        ):
            return False
    for item in proposals:
        ids = [rows[n - 1][0] for n in sorted(item["evidence"])]
        stamp = max(rows[n - 1][1]["ts"] for n in item["evidence"])
        kind, topic, due = item["kind"], item["topic"], item["due_ms"]
        if due and due <= now and item["state"] != "cancelled":
            continue
        if item["ref"]:
            base = prior[item["ref"] - 1]
            state = "withdrawn" if item["state"] == "cancelled" else "open"
            evidence = list(dict.fromkeys(json.loads(base["evidence"]) + ids))[-24:]
            db.execute(
                """UPDATE social_evening_plans SET state=?,topic=?,due_ms=?,evidence=?,
                 last_ms=?,updated_ms=?,revision=revision+1 WHERE id=? AND revision=? AND state='open'""",
                (state, topic, due, json.dumps(evidence), stamp, now, base["id"], base["revision"]),
            )
            continue
        if db.execute(
            f"""SELECT 1 FROM social_evening_plans WHERE {WHERE} AND day=? AND kind=?
            AND ((topic=? AND due_ms IS ?) OR EXISTS (SELECT 1 FROM json_each(evidence)
                WHERE value IN (SELECT value FROM json_each(?)))) LIMIT 1""",
            (*scope, day, kind, topic, due, json.dumps(ids)),
        ).fetchone():
            continue
        db.execute(
            """INSERT INTO social_evening_plans(day,person_id,account_id,chat_id,bound_ms,role,
            kind,topic,evidence,last_ms,due_ms,state,updated_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
            (day, *scope, kind, topic, json.dumps(ids), stamp, due, now),
        )
    stamp, pk = max((m["ts"], pk) for pk, m, new in rows if new)
    social_buffer.analyzed(db, scope[0], stamp, pk, now)
    db.executemany(
        "UPDATE social_evening_inputs SET state='done' WHERE msg_pk=?",
        [(pk,) for pk, _, new in rows if new],
    )
    return True


def run_one(db, *, clock=milliseconds, extract=None):
    """Lease once, release the DB lock for the tool-free Hermes invocation, then revalidate."""
    if not _enabled(db):
        return False
    from .social_triage import _rpc

    if not _pending(db, clock(), 1):
        return False
    with transaction(db):
        job = _claim(db, clock())
    if not job:
        return False
    try:
        payload = job[4]
        result = extract(payload) if extract else _rpc("social_evening.py", payload)
        proposals = _validate(payload, result)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError):
        LOG.warning("Evening extraction unavailable. Input remains locally leased.")
        return False
    with transaction(db):
        return _enabled(db) and _save(db, job, proposals, clock())


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _binding(data):
    info = apple_actions.apple_status(data)
    if (
        info.get("ready") is True
        and info.get("social_writable") is True
        and re.fullmatch("[0-9a-f]{32}", info.get("binding") or "")
    ):
        return info["binding"]


def _settled(db, p):
    day = date.fromisoformat(p["day"])
    end = int(datetime(day.year, day.month, day.day, 22, tzinfo=ZONE).timestamp() * 1000)
    return not db.execute(
        """SELECT 1 FROM social_inputs i JOIN social_role_inputs r USING(msg_pk)
        LEFT JOIN social_evening_inputs e USING(msg_pk) WHERE i.account_id=? AND i.chat_id=?
        AND i.person_id=? AND i.bound_ms=? AND i.valid=1 AND r.role=?
        AND i.ts>? AND i.ts<=? AND (e.msg_pk IS NULL OR e.state='running') LIMIT 1""",
        (p["account_id"], p["chat_id"], p["person_id"], p["bound_ms"], p["role"], end - 86_400_000, end),
    ).fetchone()


def _open(db, number):
    if type(number) is not int or not 0 < number < 2**63 or not _enabled(db):
        raise ValueError("候选计划不可用")
    p = db.execute(
        "SELECT * FROM social_evening_plans WHERE id=? AND state='open'", (number,)
    ).fetchone()
    live = p and _live(db, p)
    if not live:
        raise ValueError("候选已处理、身份变更或来源失效")
    return p, live


def _head(db, p):
    return db.execute(
        """SELECT max(msg_pk) FROM social_inputs WHERE person_id=? AND account_id=?
        AND chat_id=? AND bound_ms=?""",
        _scope(p)[:4],
    ).fetchone()[0]


def preview(data, payload):
    now = milliseconds()
    if (
        type(payload) is not dict
        or set(payload) != {"id", "due_ms"}
        or type(payload["due_ms"]) is not int
        or not now < payload["due_ms"] < 253402214399000
    ):
        raise ValueError("请逐项填写明确的未来提醒时间")
    binding = _binding(data)
    if not binding:
        raise ValueError("请先确认 Mac 在线且「社交」清单可写")
    with connect(data / "archive.sqlite3", write=True) as db, transaction(db):
        p, live = _open(db, payload["id"])
        if not _settled(db, p):
            raise ValueError("本轮对话仍在核对中，请等晚间处理完成再预览")
        token = secrets.token_urlsafe(32)
        expires = min(now + TTL, payload["due_ms"])
        db.execute(
            "DELETE FROM social_evening_previews WHERE expires_ms<=? OR plan_id=?", (now, p["id"])
        )
        db.execute(
            """INSERT INTO social_evening_previews(token_hash,plan_id,revision,binding,title,due_ms,expires_ms,head_pk)
             VALUES(?,?,?,?,?,?,?,?)""",
            (
                _digest(token),
                p["id"],
                p["revision"],
                binding,
                live["title"],
                payload["due_ms"],
                expires,
                _head(db, p),
            ),
        )
        return {
            "token": token,
            "title": live["title"],
            "due_ms": payload["due_ms"],
            "expires_ms": expires,
            "target_list": "社交",
            "id": p["id"],
        }


def approve(data, payload):
    if (
        type(payload) is not dict
        or set(payload) != {"token", "approve"}
        or payload["approve"] is not True
        or not isinstance(payload["token"], str)
    ):
        raise ValueError("请逐项确认有效预览")
    binding = _binding(data)
    with connect(data / "archive.sqlite3", write=True) as db, transaction(db):
        now = milliseconds()
        if not _enabled(db):
            raise ValueError("候选计划不可用")
        token = _digest(payload["token"])
        v = db.execute(
            "SELECT * FROM social_evening_previews WHERE token_hash=? AND expires_ms>?", (token, now)
        ).fetchone()
        if not v or not binding or binding != v["binding"]:
            raise ValueError("预览已失效或清单绑定不符")
        p, live = _open(db, v["plan_id"])
        if (
            not _settled(db, p)
            or p["revision"] != v["revision"]
            or live["title"] != v["title"]
            or _head(db, p) != v["head_pk"]
            or db.execute(
                """SELECT 1 FROM social_evening_plans WHERE person_id=? AND approved_title=?
                AND due_ms=? AND state IN ('approved','requested','reminded','review')""",
                (p["person_id"], v["title"], v["due_ms"]),
            ).fetchone()
        ):
            raise ValueError("对话、计划已变化或此提醒已提交，请重新核对")
        request = _digest(f"evening/{p['day']}/{p['id']}/{v['due_ms']}/{binding}/{v['title']}")[:32]
        db.execute(
            """UPDATE social_evening_plans SET state='approved',updated_ms=?,approved_ms=?,
            due_ms=?,expires_ms=?,request_id=?,binding=?,approved_title=?,head_pk=? WHERE id=?""",
            (
                now,
                now,
                v["due_ms"],
                v["expires_ms"],
                request,
                binding,
                v["title"],
                v["head_pk"],
                p["id"],
            ),
        )
        db.execute("DELETE FROM social_evening_previews WHERE plan_id=?", (p["id"],))
        social_poll.request(db, p["account_id"], p["chat_id"], now)
        return {"state": "approved", "id": p["id"]}


def dismiss(data, payload):
    if type(payload) is not dict or set(payload) != {"id", "dismiss"} or payload["dismiss"] is not True:
        raise ValueError("请逐项确认忽略")
    with connect(data / "archive.sqlite3", write=True) as db, transaction(db):
        p, _ = _open(db, payload["id"])
        db.execute(
            "UPDATE social_evening_plans SET state='dismissed',updated_ms=? WHERE id=?",
            (milliseconds(), p["id"]),
        )
        db.execute("DELETE FROM social_evening_previews WHERE plan_id=?", (p["id"],))
        return {"id": p["id"], "state": "dismissed"}


def _receipt(db, p, now, status):
    if status in ("pending", "dispatched") or (status == "not_found" and now - p["updated_ms"] < LEASE):
        return
    with transaction(db):
        db.execute(
            """UPDATE social_evening_plans SET state=?,updated_ms=? WHERE id=? AND state='requested'""",
            ("reminded" if status == "created" else "review", now, p["id"]),
        )


def dispatch(db, data, *, clock=milliseconds):
    """Reconcile receipts; reserve at most one operation per live Mac poll. No blind retries."""
    if not _enabled(db):
        return
    for p in db.execute("SELECT * FROM social_evening_plans WHERE state='requested'").fetchall():
        receipt = apple_actions.reminder_status(data, p["request_id"])
        _receipt(db, p, clock(), receipt.get("status"))
    if not db.execute("SELECT 1 FROM social_evening_plans WHERE state='approved'").fetchone():
        return
    binding = _binding(data)
    with transaction(db):
        now = clock()
        for p in db.execute("""SELECT * FROM social_evening_plans WHERE state='approved'
             ORDER BY approved_ms,id""").fetchall():
            live = _live(db, p) if _enabled(db) else None
            if (
                not live
                or live["title"] != p["approved_title"]
                or p["head_pk"] != _head(db, p)
                or p["expires_ms"] <= now
                or (binding and binding != p["binding"])
            ):
                # Nothing has been submitted. Burn this exact approval and let
                # the owner explicitly preview again if the source is still valid.
                db.execute(
                    """UPDATE social_evening_plans SET state=?,updated_ms=?,approved_ms=NULL,
                     request_id=NULL,approved_title=NULL,binding=NULL,head_pk=NULL,expires_ms=NULL,
                     revision=revision+1 WHERE id=? AND state='approved'""",
                    ("withdrawn" if not live else "open", now, p["id"]),
                )
                continue
            if not binding or not _settled(db, p):
                continue
            if not social_poll.fresh(db, p["account_id"], p["chat_id"], p["approved_ms"], now):
                social_poll.request(db, p["account_id"], p["chat_id"], now)
                continue
            db.execute(
                "UPDATE social_evening_plans SET state='requested',updated_ms=? WHERE id=?",
                (now, p["id"]),
            )
            break
        else:
            return
    result = apple_actions.create_reminder(
        data, request_id=p["request_id"], binding=binding, title=p["approved_title"], due_ms=p["due_ms"]
    )
    _receipt(db, p, clock(), result.get("status"))


def worker(data, config, stop, *, actions=False):
    """Each background lane owns a connection. Inference cannot stall daily delivery."""
    with connect(data / "archive.sqlite3", write=True) as db:
        while not stop.is_set() and "WeChat" in (config / "networks").read_text().splitlines():
            try:
                if actions:
                    dispatch(db, data)
                elif run_one(db):
                    continue
            except (sqlite3.Error, OSError, ValueError):
                LOG.warning("Evening review busy or unavailable.")
            stop.wait(5 if actions else 30)
