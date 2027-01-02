"""Owner-only decision ledger. Archive messages stay the sole source of chat bodies.

Live decisions and replays have distinct keys. Only the live branch is ever
consumed by triage. Replays may publish references and decisions, never jobs.
"""

import hashlib
import json

from . import social_buffer, social_context, social_grants, social_leader, social_triage
from .followup_rules import intake_mode, triage_excluded
from .followup_store import milliseconds

POLICY = "social-audit-v1"
FIELDS = ("event", "action", "hook")


def ensure(db, now):
    db.execute("""CREATE TABLE IF NOT EXISTS social_audits(
        msg_pk INTEGER NOT NULL REFERENCES social_inputs, mode TEXT NOT NULL CHECK(mode IN ('live','replay')),
        recorded_ms INTEGER NOT NULL, data TEXT NOT NULL CHECK(json_valid(data)),
        PRIMARY KEY(mode,msg_pk)) WITHOUT ROWID""")
    db.execute("INSERT OR IGNORE INTO meta VALUES ('social_audit_since',?)", (str(now),))


def enabled(db):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_audits'").fetchone())


def _encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _action(action, hook, status, reason, capability=None):
    return {"action": action, "hook": hook, "status": status, "reason": reason, "capability": capability}


def _policy(db, r, now, *, replay=False):
    person = r["person_id"]
    muted = bool(
        db.execute(
            """SELECT p.muted OR EXISTS (SELECT 1 FROM person_tags pt
        JOIN tags t USING(tag_id) WHERE pt.person_id=p.person_id AND t.muted)
        FROM people p WHERE p.person_id=?""",
            (person,),
        ).fetchone()[0]
    )
    current = intake_mode(db, person)
    old = db.execute(
        "SELECT received_mode FROM message_work WHERE msg_pk=? AND change_key='initial'", (r["msg_pk"],)
    ).fetchone()
    mode = current if not old or old[0] == "planning" else old[0] if current != "excluded" else current
    grants = []
    apple = []
    minutes = None
    source = social_buffer.role_input(db, r["msg_pk"])
    if source:
        mode = "excluded" if current == "excluded" else "notify_only"
    for cap in () if replay else social_grants.ALL_CAPABILITIES:
        gid = (
            social_leader.grant_id(db, r)
            if cap == social_leader.CAP
            else r["game_id"]
            if cap == "game.create"
            else r["watch_id"]
        )
        if not gid:
            continue
        rule = social_grants.resolve(db, person, r["account_id"], r["chat_id"], r["ts"], now, cap)
        if rule and rule["id"] == gid and rule["bound_ms"] == r["bound_ms"]:
            grants.append(cap)
            if rule["execution"] == "apple":
                apple.append(cap)
            minutes = rule.get("effective_wait_minutes", rule["wait_minutes"])
    return {
        "mode": mode,
        **({"role": source["role"]} if source else {}),
        "grants": grants,
        "muted": muted,
        "wait_minutes": minutes,
        "apple_capabilities": apple,
        "automatic_writes": bool(apple),
    }


def _events(db, r, ids):
    result = []
    for eid in sorted(ids):
        row = db.execute(
            """SELECT id,kind,phase,revision,due_ms,proposed_ms FROM social_events
            WHERE id=? AND person_id=? AND account_id=? AND chat_id=? AND bound_ms=?""",
            (eid, r["person_id"], r["account_id"], r["chat_id"], r["bound_ms"]),
        ).fetchone()
        if row:
            evidence = [
                x[0]
                for x in db.execute(
                    """SELECT s.msg_pk FROM social_event_sources s
                JOIN social_inputs i USING(msg_pk) WHERE s.event_id=? AND (i.ts,i.msg_pk)<=(?,?)
                ORDER BY i.ts DESC,i.msg_pk DESC LIMIT 20""",
                    (eid, r["ts"], r["msg_pk"]),
                )
            ]
            result.append({**dict(row), "evidence": evidence[::-1]})
    return result


def _associated(db, pk):
    return {a[0] for a in db.execute("SELECT event_id FROM social_event_sources WHERE msg_pk=?", (pk,))}


def _device_actions(actions, policy, owner, *, replay=False):
    """Project only the Apple leg of each possible operation. No dispatch authority."""
    operations = (
        {"reply.complete": "complete", "game.create": "create"}
        if owner
        else {"reply.create": "create", social_leader.CAP: "create"}
    )
    for candidate in actions:
        cap = candidate["hook"]
        if cap not in operations:
            continue
        op = operations[cap]
        status, reason = "blocked", "本次没有适用的 Apple 持续授权。"
        if replay:
            reason = "隔离回放不载入授权，不创建或勾选真实提醒。"
        elif candidate.get("execution") == "apple" or cap in policy.get("apple_capabilities", ()):
            status, reason = candidate["status"], candidate["reason"]
        elif cap in policy["grants"]:
            reason = "本次授权仅供本机模拟，不能写入 Apple 提醒。"
        yield _action("reminder." + op, "eventkit." + op, status, reason, cap)


def _decisions(db, r, policy, plan, facts, events, mode, engine):
    """Keep the recommendation even when no executable path exists."""
    results = []
    owner = r["direction"] == "owner"
    if not facts:
        results.append(
            _action("event.observe", "local_only", "observed", "保留本条语境，没有新的事件或状态修订。")
        )
    else:
        revision = db.execute("SELECT 1 FROM social_revisions WHERE msg_pk=?", (r["msg_pk"],)).fetchone()
        evidence = _associated(db, r["msg_pk"])
        why = (
            "保存新事件或状态修订。"
            if revision
            else (
                "补充同一事件的证据，状态不变。" if evidence else "事实未满足状态转换条件，仅记录观察。"
            )
        )
        results.append(_action("event.observe", "local_only", "observed", why))

    def candidate(action, cap, possible, missing):
        if not possible:
            state, reason = "skipped", missing
        elif policy["muted"] or policy["mode"] == "excluded":
            state, reason = "blocked", "联系人已静默或排除。"
        elif mode == "replay":
            state, reason = (
                "blocked",
                "隔离回放未载入个人授权，不启动计时或投递动作。原始授权见实机记录。",
            )
        elif cap not in policy["grants"]:
            state, reason = "blocked", "消息到达和复核时没有同一份有效的个人授权，未启动或执行。"
        elif (
            cap == "game.create"
            and not db.execute(
                "SELECT 1 FROM social_effects WHERE source_pk=? AND capability='game.create'",
                (r["msg_pk"],),
            ).fetchone()
        ):
            state, reason = "skipped", "邀约与确认未匹配同一授权，或约定时间不符合执行条件。"
        elif cap in policy["apple_capabilities"]:
            state, reason = "pending", "有「社交」清单持续授权，等待同步及执行条件复核。"
        else:
            state, reason = "pending", "有个人模拟授权，等待同步或执行条件复核。"
        results.append(_action(action, cap, state, reason, cap))

    if policy.get("role") == "leader":
        planned = db.execute(
            "SELECT 1 FROM social_leader_actions WHERE source_pk=?", (r["msg_pk"],)
        ).fetchone()
        candidate(
            "reminder.create",
            social_leader.CAP,
            planned,
            "没有经实时授权和双重核实的新交办，或已合并、处于静默时段。",
        )
    elif not owner:
        candidate("reply.watch", "reply.create", True, "")
    else:
        linked = db.execute(
            """SELECT 1 FROM social_windows w JOIN social_effects e ON e.window_id=w.id
            WHERE w.reply_pk=? AND e.capability='reply.create'
            AND e.state IN ('simulated','apple_pending','apple_sent','created')""",
            (r["msg_pk"],),
        ).fetchone()
        candidate("reminder.complete", "reply.complete", linked, "本次回复没有可勾选的原待回复项。")
    game = any(f["kind"] == "game" and f["phase"] == "accepted" for f in facts)
    ready = (
        game
        and owner
        and any(
            e["kind"] == "game" and e["phase"] == "accepted" and (e["due_ms"] or 0) > r["ts"]
            for e in events
        )
    )
    if not policy.get("role"):
        candidate(
            "reminder.create", "game.create", ready, "缺少明确的游戏邀约、本人确认或双方一致的未来时间。"
        )
    allowed = social_triage._routes(db, r["person_id"]) if policy["mode"] == "planning" else set()
    for route in plan["routes"]:
        key = tuple(route[k] for k in FIELDS)
        if owner or key not in allowed:
            status, reason = "blocked", "当前关系模板或有效订阅不允许自动建立这类本地事项。"
        elif mode == "replay" or engine != "model":
            status, reason = "blocked", "隔离回放或保守降级只记录建议。"
        else:
            status, reason = "proposed", "等待本地跟进处理器复核身份、权限和来源。"
        results.append(_action(route["action"], route["hook"], status, reason))
    if not plan["routes"] and plan["intent"] in ("reply", "followup") and not owner:
        results.append(
            _action(
                "reply.open",
                "open_reply",
                "blocked" if policy["mode"] != "planning" else "skipped",
                "当前关系模板不自动建立本地待办。"
                if policy["mode"] != "planning"
                else "模型未提出有效的自动建单路径。",
            )
        )
    if owner or plan["report"] == "none":
        status, reason = (
            "skipped",
            "本人回复不触发来信上报。" if owner else "本轮未建议向 Telegram 上报。",
        )
    elif mode == "replay" or engine != "model" or policy["muted"] or policy["mode"] == "excluded":
        status, reason = "blocked", "回放、降级、排除或静默会阻止上报。"
    else:
        status, reason = "proposed", "等待上报去重与最新回复核对。"
    results.append(_action("telegram.report", "social_report", status, reason))
    return [*results, *_device_actions(results, policy, owner, replay=mode == "replay")]


def record(db, r, payload, facts, plan, engine, now, *, mode="live", history=None, fact_engine=None):
    pk = r["msg_pk"]
    history = history or {"historical": [], "excluded": []}
    refs = [
        {
            "msg_pk": m["msg_pk"],
            "ts": m["ts"],
            "direction": m["direction"],
            "kind": m["kind"],
            "historical": m["msg_pk"] in history["historical"],
            "current": m["msg_pk"] == pk,
            "digest": _digest(m["text"]),
        }
        for m in payload["messages"]
    ]
    ids = _associated(db, pk) | {e["id"] for e in payload["open_events"]}
    events = _events(db, r, ids)
    policy = _policy(db, r, now, replay=mode == "replay")
    data = {
        "version": POLICY,
        "engine": engine,
        "fact_engine": fact_engine or engine,
        "context": refs,
        "excluded": history["excluded"],
        "before": payload["open_events"],
        "facts": facts,
        "proposal": plan,
        "events": events,
        "policy": policy,
        "actions": _decisions(db, r, policy, plan, facts, events, mode, engine),
    }
    db.execute(
        "INSERT INTO social_audits(msg_pk,mode,recorded_ms,data) VALUES(?,?,?,?)",
        (pk, mode, now, _encode(data)),
    )
    return data


def _load(db, pk, mode):
    if enabled(db):
        row = db.execute(
            "SELECT data,recorded_ms FROM social_audits WHERE msg_pk=? AND mode=?", (pk, mode)
        ).fetchone()
        if row:
            return {**json.loads(row[0]), "recorded_ms": row[1]}


def _materialize(db, r, refs):
    from .social_lifecycle import _current

    scope = bool(r["valid"] and _current(db, r))
    rows = []
    for saved in refs:
        ref = dict(saved)
        digest = ref.pop("digest")
        m = db.execute(
            """SELECT m.kind,m.text,m.is_sender,m.sender_id,m.edited_at,m.deleted,m.ts,
            i.valid,i.person_id,i.bound_ms FROM messages m LEFT JOIN social_inputs i USING(msg_pk)
            WHERE m.msg_pk=? AND m.account_id=? AND m.chat_id=?""",
            (ref["msg_pk"], r["account_id"], r["chat_id"]),
        ).fetchone()
        ok = (
            scope
            and m
            and m["ts"] == ref["ts"]
            and ("TEXT" if m["kind"] == "TEXT" else "MEDIA") == ref["kind"]
            and m["ts"] >= r["bound_ms"]
            and not m["deleted"]
            and not m["edited_at"]
            and m["is_sender"] == int(ref["direction"] == "owner")
            and (
                ref["historical"]
                or (m["valid"] and m["person_id"] == r["person_id"] and m["bound_ms"] == r["bound_ms"])
            )
        )
        if ok and ref["historical"]:
            ok = not social_context._history_reason(db, ref["msg_pk"], ref["direction"])
        if ok and ref["direction"] == "peer":
            ok = db.execute(
                """SELECT 1 FROM identities WHERE person_id=? AND sender_id=?
                AND account_id=? AND enabled_since_ms=?""",
                (r["person_id"], m["sender_id"], r["account_id"], r["bound_ms"]),
            ).fetchone()
        text = social_context._body(m["kind"], m["text"]) if ok else ""
        redacted = not text or _digest(text) != digest
        rows.append({**ref, "text": "" if redacted else text, "redacted": redacted})
    return rows


def approved_plan(db, job, allowed):
    """Consume an immutable live proposal only. None means not ready, False means stale."""
    from .social_lifecycle import _input

    pk = job["msg_pk"]
    r = _input(db, pk)
    if not r or not r["valid"] or r["person_id"] != job["person_id"] or r["direction"] != "peer":
        return False
    if r["state"] in ("buffered", "queued", "running"):
        return None
    data = _load(db, pk, "live")
    if not data or data["version"] != POLICY or data["engine"] != "model":
        return False
    if any(
        m["redacted"] and src["digest"] != _digest("")
        for m, src in zip(_materialize(db, r, data["context"]), data["context"], strict=True)
    ):
        return False
    plan = data["proposal"]
    candidates = {(a["action"], a["hook"]) for a in data["actions"] if a["status"] == "proposed"}
    routes = [
        route
        for route in plan["routes"]
        if tuple(route[k] for k in FIELDS) in allowed and (route["action"], route["hook"]) in candidates
    ]
    report = plan["report"] if ("telegram.report", "social_report") in candidates else "none"
    return social_triage.validate({"routes": routes, "report": report}, allowed)


def _original(db, r):
    pk = r["msg_pk"]
    job = db.execute("SELECT * FROM social_triage WHERE msg_pk=?", (pk,)).fetchone()
    rows = db.execute(
        """SELECT e.id,v.phase,e.kind FROM social_events e JOIN social_revisions v
        ON v.event_id=e.id WHERE v.revision=(SELECT max(t.revision) FROM social_revisions t
        JOIN social_inputs i USING(msg_pk) WHERE t.event_id=e.id AND (i.ts,i.msg_pk)<=(?,?))
        AND e.person_id=? AND e.account_id=? AND e.chat_id=? AND e.bound_ms=?
        AND e.last_ts>=? ORDER BY e.id DESC LIMIT 12""",
        (r["ts"], pk, r["person_id"], r["account_id"], r["chat_id"], r["bound_ms"], r["ts"] - 2700000),
    )
    result = {
        "events": [dict(e) for e in rows],
        "report": job["notice"] if job else "none",
        "received_watch": bool(r["watch_id"]),
        "received_game": bool(r["game_id"]),
        "windows": db.execute(
            "SELECT count(*) FROM social_windows WHERE first_pk=? OR reply_pk=?", (pk, pk)
        ).fetchone()[0],
        "effects": db.execute("SELECT count(*) FROM social_effects WHERE source_pk=?", (pk,)).fetchone()[
            0
        ],
    }
    live = _load(db, pk, "live")
    result["context_count"] = (
        len(live["context"])
        if live
        else db.execute(
            """SELECT count(*) FROM
        (SELECT 1 FROM social_inputs WHERE account_id=? AND chat_id=? AND person_id=? AND bound_ms=?
        AND valid=1 AND ts>=? AND (ts,msg_pk)<=(?,?) LIMIT 20)""",
            (
                r["account_id"],
                r["chat_id"],
                r["person_id"],
                r["bound_ms"],
                r["ts"] - 2700000,
                r["ts"],
                pk,
            ),
        ).fetchone()[0]
    )
    return result


def _legacy(db, r, original):
    pk = r["msg_pk"]
    messages = []
    if r["valid"] and not triage_excluded(db, r["person_id"]):
        try:
            messages = social_context.build(db, pk, [])["messages"]
        except ValueError:
            pass
    refs = []
    for m in messages:
        if not db.execute("SELECT valid FROM social_inputs WHERE msg_pk=?", (m["msg_pk"],)).fetchone():
            continue
        refs.append(
            {
                **{k: m[k] for k in ("msg_pk", "direction", "kind", "ts")},
                "current": m["msg_pk"] == pk,
                "historical": False,
                "digest": _digest(m["text"]),
            }
        )
    job = db.execute("SELECT * FROM social_triage WHERE msg_pk=?", (pk,)).fetchone()
    ids = {e["id"] for e in original["events"]}
    events = _events(db, r, ids)
    for event in events:
        version = db.execute(
            """SELECT v.phase,v.revision,v.due_ms,v.proposed_ms FROM social_revisions v
            JOIN social_inputs i USING(msg_pk) WHERE event_id=? AND (i.ts,i.msg_pk)<=(?,?)
            ORDER BY revision DESC LIMIT 1""",
            (event["id"], r["ts"], pk),
        ).fetchone()
        if version:
            event.update(dict(version))
    policy = _policy(db, r, r["ts"])
    proposal = {
        "topic": "旧版实机记录",
        "summary": "未保存原始模型建议。按归档重建可见上下文，仅展示已记录的结果。",
        "evidence": sorted({p for e in events for p in e["evidence"]}),
        "intent": "none",
        "report": job["reason"] if job else "none",
        "routes": [],
    }
    actions = [
        _action("event.observe", "local_only", "observed", "旧版未保存逐条建议，不能追溯模型判断依据。")
    ]
    if not original["windows"] and not r["watch_id"]:
        actions.append(
            _action(
                "reply.watch",
                "reply.create",
                "blocked",
                "接收时没有个人计时授权，未启动计时。",
                "reply.create",
            )
        )
    return {
        "engine": r["engine"] or r["state"],
        "policy": policy,
        "context": refs,
        "actions": actions,
        "events": events,
        "facts": [],
        "before": [],
        "proposal": proposal,
        "excluded": [],
        "recorded_ms": (job["finished_ms"] if job else None) or r["ts"],
    }


_EFFECT_STATES = {
    "simulated": ("simulated", "本机模拟完成，没有外部写入。"),
    "waiting": ("pending", "等待同步复核。"),
    "apple_pending": ("pending", "等待配对 Mac 领取，尚未确认写入。"),
    "apple_sent": ("pending", "等待配对 Mac 回执，尚未确认写入。"),
    "failed": ("blocked", "Apple 提醒操作失败，未核验成功。"),
    "unknown": ("review", "Mac 回执不明确，需核对原项，不自动重复写入。"),
    "review": ("review", "原项或证据发生变化，等待核对。"),
    "quota": ("blocked", "已达当日授权配额。"),
    "blocked": ("blocked", "授权、绑定或执行条件复核未通过。"),
    "expired": ("blocked", "已过最晚执行时间。"),
}


def _effect_result(db, action, effect):
    """Only the matched Mac acknowledgement can prove a successful write."""
    state = effect["state"]
    apple = bool(social_grants.apple_binding(db, effect["grant_id"]))
    expected = "completed" if action["capability"] == "reply.complete" else "created"
    verb = "勾选原提醒" if expected == "completed" else "创建提醒"
    status, reason = _EFFECT_STATES.get(state, ("review", "执行状态不明确，等待核对。"))
    if (
        apple
        and state in (expected, "review")
        and db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_apple_jobs'").fetchone()
    ):
        receipt = db.execute(
            "SELECT receipt FROM social_apple_jobs WHERE effect_id=?", (effect["id"],)
        ).fetchone()
        if receipt and receipt[0] == expected:
            if state == expected:
                status, reason = "executed", f"配对 Mac 已核验在「社交」清单中{verb}。"
            else:
                reason = f"Mac 曾确认在「社交」清单中{verb}，原项或证据已变化，需核对。"
    action.update(status=status, reason=reason, execution="apple" if apple else "simulation")


def _awaiting_original(db, r, action):
    """An owner reply can precede the creation receipt or cancel an unclaimed request."""
    original = db.execute(
        """SELECT e.state FROM social_windows w JOIN social_effects e ON e.window_id=w.id
        WHERE w.reply_pk=? AND w.grant_id=? AND e.grant_id=w.grant_id
        AND e.capability='reply.create'""",
        (r["msg_pk"], r["watch_id"]),
    ).fetchone()
    state = original[0] if original else None
    if state in ("unknown", "review"):
        action.update(status="review", reason="原提醒的创建结果需核对，未自动勾选。")
    elif state not in ("apple_pending", "apple_sent", "created", "simulated"):
        action.update(status="skipped", reason="原待回复提醒没有成功创建，无需勾选。")
    elif state in ("apple_pending", "apple_sent"):
        action.update(status="pending", reason="等待原提醒的创建回执，尚未提交勾选。")
    elif state == "created":
        now = milliseconds()
        rule = social_grants.resolve(
            db, r["person_id"], r["account_id"], r["chat_id"], r["ts"], now, "reply.complete"
        )
        if not rule or rule["id"] != r["watch_id"] or now - r["ts"] > 900_000:
            action.update(status="blocked", reason="原提醒回执到达时，勾选授权或执行时限已失效。")


def _outcomes(db, r, detail):
    pk = r["msg_pk"]
    # Device lines mirror the matching capability's current receipt, including
    # a receipt arriving after the original audit snapshot or a later revoke.
    actions = [a for a in detail["actions"] if not a["hook"].startswith("eventkit.")]
    job = db.execute("SELECT state,notice FROM social_triage WHERE msg_pk=?", (pk,)).fetchone()
    actual = social_triage._actual(db, pk)
    for _, action, hook in actual:
        if not any(a["action"] == action and a["hook"] == hook for a in actions):
            actions.append(_action(action, hook, "executed", "本地执行记录已核验。"))
    for a in actions:
        if (a["action"], a["hook"]) in {(v[1], v[2]) for v in actual}:
            a.update(status="executed", reason="已核对本地动作记录。")
        elif a["capability"]:
            effect = db.execute(
                """SELECT id,state,grant_id FROM social_effects WHERE source_pk=? AND capability=?
                AND person_id=? AND grant_id=?""",
                (
                    pk,
                    a["capability"],
                    r["person_id"],
                    social_leader.grant_id(db, r)
                    if a["capability"] == social_leader.CAP
                    else r["game_id"]
                    if a["capability"] == "game.create"
                    else r["watch_id"],
                ),
            ).fetchone()
            if effect:
                _effect_result(db, a, effect)
            elif a["status"] == "pending" and a["capability"] == "reply.complete":
                _awaiting_original(db, r, a)
            elif a["status"] == "pending" and a["capability"] == "reply.create":
                win = db.execute(
                    """SELECT id,state FROM social_windows WHERE person_id=? AND account_id=?
                    AND chat_id=? AND grant_id=? AND start_ms<=? ORDER BY start_ms DESC LIMIT 1""",
                    (r["person_id"], r["account_id"], r["chat_id"], r["watch_id"], r["ts"]),
                ).fetchone()
                if win:
                    a.update(
                        status="pending" if win["state"] == "open" else "skipped",
                        reason=f"合并到回复计时 #{win['id']}。"
                        + {
                            "answered": "本人已回复。",
                            "expired": "已过期。",
                            "merged": "仍有未完成的原项，保留原提醒。",
                            "blocked": "授权复核未通过。",
                            "withdrawn": "来信已撤回。",
                            "notified": "同轮已有提醒请求，不重复建项。",
                            "failed": "首条提醒创建失败。",
                            "quota": "已达当日授权配额。",
                        }.get(win["state"], "等待到点复查。"),
                    )
        elif a["status"] == "proposed" and job and job["state"] not in ("queued", "running"):
            if a["hook"] == "social_report":
                a.update(
                    status={
                        "sent": "executed",
                        "sending": "pending",
                        "pending": "pending",
                        "unknown": "review",
                    }.get(job["notice"], "skipped"),
                    reason={
                        "sent": "报告已送达。",
                        "pending": "等待上报。",
                        "unknown": "回执不明，待核对。",
                    }.get(job["notice"], "按最新状态去重或抑制。"),
                )
            else:
                a.update(status="skipped", reason="复核后未执行，可能已处理、权限变化或证据失效。")
    detail["actions"] = [
        *actions,
        *_device_actions(actions, detail["policy"], r["direction"] == "owner"),
    ]


def _isolated(data, owner):
    """Project older replay records without suggesting the live service is still disabled."""
    policy = data["policy"]
    policy.update(automatic_writes=False, grants=[], apple_capabilities=[], wait_minutes=None)
    actions = [a for a in data["actions"] if not a["hook"].startswith("eventkit.")]
    for action in actions:
        if action["status"] not in ("blocked", "skipped", "observed"):
            action.update(status="blocked", reason="隔离回放仅保留分析，不执行动作。")
        action.pop("execution", None)
    data["actions"] = [*actions, *_device_actions(actions, policy, owner, replay=True)]


def inspect(db, mode=None, msg_pk=None):
    """Full transcripts are projected only through the authenticated private console."""
    if mode not in ("live", "replay", None) or (
        msg_pk is not None and (type(msg_pk) is not int or not 0 < msg_pk < 2**63)
    ):
        raise ValueError("无效的审计范围")
    from .social_lifecycle import _current

    available = {"live": 0, "replay": 0}
    if enabled(db):
        available["live"] = db.execute(
            "SELECT count(*) FROM social_inputs WHERE state IN ('done','local')"
        ).fetchone()[0]
        available["replay"] = db.execute(
            "SELECT count(*) FROM social_audits WHERE mode='replay'"
        ).fetchone()[0]
    mode = mode or ("replay" if available["replay"] else "live")
    result = {
        "available": available,
        "mode": mode,
        "records": [],
        "detail": None,
        "automatic_writes": False,
    }
    if not available[mode]:
        return result
    criteria = "i.state IN ('done','local')" if mode == "live" else "x.msg_pk IS NOT NULL"
    query = f"""SELECT i.*,p.alias,m.text,m.kind,m.deleted,m.edited_at,x.recorded_ms,
        json_extract(x.data,'$.engine') AS decision_engine,
        json_extract(x.data,'$.proposal.intent') AS intent FROM social_inputs i
        JOIN people p USING(person_id) JOIN messages m USING(msg_pk)
        LEFT JOIN social_audits x ON x.msg_pk=i.msg_pk AND x.mode=? WHERE {criteria}"""
    batch = db.execute(query + " ORDER BY i.ts DESC,i.msg_pk DESC LIMIT 100", (mode,)).fetchall()
    if msg_pk and not any(r["msg_pk"] == msg_pk for r in batch):
        batch += db.execute(query + " AND i.msg_pk=?", (mode, msg_pk)).fetchall()
    scopes = {}
    for r in batch:
        key = (r["person_id"], r["account_id"], r["chat_id"], r["bound_ms"])
        if key not in scopes:
            scopes[key] = _current(db, r)
        preview = (
            social_context._body(r["kind"], r["text"])
            if r["valid"] and not r["deleted"] and not r["edited_at"] and scopes[key]
            else ""
        )
        result["records"].append(
            {
                "msg_pk": r["msg_pk"],
                "ts": r["ts"],
                "alias": r["alias"],
                "direction": r["direction"],
                "engine": r["decision_engine"] or r["engine"],
                "preview": preview[:50],
                "intent": r["intent"] if preview else None,
                "legacy": r["recorded_ms"] is None,
            }
        )
    selected = next((r for r in batch if msg_pk is None or r["msg_pk"] == msg_pk), None)
    if not selected:
        return result
    r = selected
    pk = r["msg_pk"]
    original = _original(db, r)
    stored = _load(db, pk, mode)
    if not stored and mode == "replay":
        return result
    detail = stored or _legacy(db, r, original)
    detail.update(
        msg_pk=pk,
        ts=r["ts"],
        alias=r["alias"],
        direction=r["direction"],
        legacy=not stored,
        report=original["report"] if mode == "live" else "none",
        original=original if mode == "replay" else None,
    )
    detail["context"] = _materialize(db, r, detail["context"])
    if any(m["redacted"] for m in detail["context"]):
        detail["proposal"].update(
            topic="部分证据不可用", summary="原消息已变更、撤回或被过滤，已隐藏当时的摘要。"
        )
    if mode == "live":
        result["automatic_writes"] = social_grants.automatic_writes(db, milliseconds(), r["person_id"])
        _outcomes(db, r, detail)
    else:
        _isolated(detail, r["direction"] == "owner")
    result["detail"] = detail
    return result


def summaries(db, person_id, *, pk=None, limit=10):
    """MCP projections omit transcripts, model prose, raw grants and routing identifiers."""
    if not enabled(db):
        return []
    from .social_lifecycle import _current

    rows = db.execute(
        """SELECT x.msg_pk,x.mode,x.data FROM social_audits x JOIN social_inputs i USING(msg_pk)
        WHERE i.valid=1 AND (? IS NULL OR i.person_id=?) AND (? IS NULL OR x.msg_pk=?)
        AND NOT EXISTS(SELECT 1 FROM person_tags WHERE person_id=i.person_id AND tag_id IN ('merchant','stranger'))
        ORDER BY i.ts DESC,x.msg_pk DESC,x.mode LIMIT ?""",
        (person_id, person_id, pk, pk, limit),
    )
    result = []
    for row in rows:
        data = json.loads(row["data"])
        r = db.execute("SELECT * FROM social_inputs WHERE msg_pk=?", (row["msg_pk"],)).fetchone()
        if not _current(db, r):
            continue
        if row["mode"] == "live":
            _outcomes(db, r, data)
        else:
            _isolated(data, r["direction"] == "owner")
        result.append(
            {
                "msg_pk": r["msg_pk"],
                "mode": row["mode"],
                "intent": data["proposal"]["intent"],
                "actions": data["actions"],
                "context_count": len(data["context"]),
                "historical_count": sum(c["historical"] for c in data["context"]),
                "path": f"/audit#{row['mode']}-{r['msg_pk']}",
            }
        )
    return result
