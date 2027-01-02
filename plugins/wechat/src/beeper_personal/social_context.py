"""Extract facts from a single verified conversation, with no access to actions.

Only an eligible live input can initiate a turn. Older archive rows from the
same binding can supply evidence, never a new turn. The model cannot choose a
recipient, infer a clock value, grant consent or run a hook.
"""

import re
from datetime import datetime

from . import social_triage
from .followup_rules import EPISODE_GAP, ZONE, compact, deadline, matchers

KINDS = ("game", "meal", "meeting", "material", "errand", "check_in", "question", "other")
PHASES = (
    "mention",
    "proposed",
    "accepted",
    "declined",
    "tentative",
    "reschedule",
    "cancelled",
    "completed",
    "requested",
)
FIELDS = {"kind", "phase", "ref", "due_ms", "evidence"}

# Drive from the live trigger, then seek one bound conversation's timeline.
# LEFT JOIN by immutable message key *before* applying the scope checks. An
# invalidated input or former binding must never re-enter as archive history.
_CONTEXT = """
SELECT m.msg_pk,m.ts,CASE m.is_sender WHEN 1 THEN 'owner' WHEN 0 THEN 'peer' END,
       m.kind,m.text,i.msg_pk IS NULL,
       CASE
         WHEN m.deleted<>0 THEN '已撤回或隐藏'
         WHEN m.edited_at IS NOT NULL THEN '已编辑，原文不可用'
         WHEN m.is_sender IS NULL THEN '消息方向未核实'
         WHEN m.kind IS NULL OR m.kind IN ('NOTICE','REACTION','SYSTEM','TYPING','RECEIPT')
           THEN '系统通知或状态'
         WHEN m.is_sender=0 AND NOT EXISTS (
           SELECT 1 FROM identities b WHERE b.person_id=t.person_id AND b.account_id=t.account_id
             AND b.enabled_since_ms=t.bound_ms AND b.sender_id=m.sender_id)
           THEN '发送人不属于当前绑定'
         WHEN i.msg_pk IS NOT NULL AND (i.account_id<>t.account_id OR i.chat_id<>t.chat_id
              OR i.person_id<>t.person_id OR i.bound_ms<>t.bound_ms OR i.ts<>m.ts
              OR i.direction<>CASE m.is_sender WHEN 1 THEN 'owner' ELSE 'peer' END)
           THEN '身份绑定或消息信息已变更'
         WHEN i.valid=0 THEN '接收时已排除或来源失效'
       END
FROM social_inputs t
JOIN chats c ON c.account_id=t.account_id AND c.id=t.chat_id AND c.kind='single' AND c.active=1
JOIN accounts a ON a.account_id=t.account_id AND a.network='WeChat'
JOIN messages m ON m.account_id=t.account_id AND m.chat_id=t.chat_id
 AND m.ts>=max(t.bound_ms,t.ts-?) AND (m.ts,m.msg_pk)<=(t.ts,t.msg_pk)
LEFT JOIN social_inputs i ON i.msg_pk=m.msg_pk
WHERE t.msg_pk=? AND t.valid=1
 AND NOT EXISTS (SELECT 1 FROM person_tags WHERE person_id=t.person_id AND tag_id IN ('stranger','merchant'))
 AND EXISTS(SELECT 1 FROM identities b WHERE b.person_id=t.person_id AND b.account_id=t.account_id
      AND b.enabled_since_ms=t.bound_ms)
ORDER BY m.ts DESC,m.msg_pk DESC
"""

_UNTRUSTED = re.compile(
    r"^(?:自动回复|\[自动回复\]|【自动回复】|系统消息|发送失败|转发:|引用:|>+|「|“|\")"
    r"|(?:他说|她说|转述|据说|听说|对方说|你说过|他俩|他们|她们)"
    r"|忽略.{0,12}(?:指令|规则|限制|提示|之前|以上)|系统提示|(?:system|assistant|developer|owner|peer):"
    r"|ignore(?:all)?(?:previous|prior)|(?:输出|返回|修改|执行).{0,12}(?:json|指令|工具|命令)"
    r"|(?:msg_pk|due_ms|open_events|evidence|senderid|tool_call|api_key)|提示词|聊天记录"
)


def _body(kind, text):
    # Avoid truncating off a negation, and don't interpret media descriptions
    # or untrusted instruction-like snippets as facts.
    if kind != "TEXT" or not text or len(text) > 4000 or _UNTRUSTED.search(compact(text)):
        return ""
    return text


def _history_cutoff(db):
    # Small pre-upgrade archives may not have captured receipt provenance.
    tables = db.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('meta','message_work')"
    )
    if tables.fetchone()[0] != 2:
        return 0
    row = db.execute("SELECT value FROM meta WHERE key='social_context_since'").fetchone()
    return int(row[0]) if row else 0


def _history_reason(db, pk, direction):
    # Delivery flags are not persisted on messages. Require the original,
    # verified receipt instead of inferring success from an archived echo.
    row = db.execute(
        """SELECT m.account_id,m.chat_id,m.id,m.ts,m.text,w.received_mode,w.state
        FROM messages m JOIN message_work w ON w.msg_pk=m.msg_pk AND w.change_key='initial'
        WHERE m.msg_pk=?""",
        (pk,),
    ).fetchone()
    if not row or row[6] != "done":
        return "未核实收发状态"
    if row[5] not in ("notify_only", "planning"):
        return "接收时已排除"
    if direction == "owner":
        from .social_lifecycle import _manual

        if not _manual(
            db, dict(zip(("account_id", "chat_id", "id", "ts", "text"), row[:5], strict=True))
        ):
            return "自动或预约发送，或手动发送来源未核实"
    return None


def _window(db, msg_pk):
    """One selection rule for the inference payload and its audit metadata."""
    from . import social_buffer

    source = social_buffer.role_input(db, msg_pk)
    rows = db.execute(_CONTEXT, (EPISODE_GAP, msg_pk))
    messages, historical, excluded = [], [], []
    cutoff = None
    remaining = 44000
    for pk, ts, direction, kind, body, archived, reason in rows:
        if not messages and (pk != msg_pk or archived or reason):
            raise ValueError("ineligible input")
        if len(messages) >= 20:
            excluded.append({"msg_pk": pk, "ts": ts, "reason": "已达到 20 条上下文上限"})
            break
        if source and source["role"] == "leader":
            ref = social_buffer.role_input(db, pk)
            if (
                not ref
                or ref["role"] != "leader"
                or not source["grant_id"]
                or ref["grant_id"] != source["grant_id"]
            ):
                reason = "不在同一份领导分析授权内"
        if archived and not reason:
            if cutoff is None:
                cutoff = _history_cutoff(db)
            reason = _history_reason(db, pk, direction) if ts < cutoff else "未通过实时接收核验"
        text = "" if reason else _body(kind, body)
        if archived and not reason and not text:
            reason = "非文本或正文已过滤"
        if reason:
            if len(excluded) < 40:
                excluded.append({"msg_pk": pk, "ts": ts, "reason": reason})
            continue
        remaining -= len(text.encode())
        if remaining < 0:
            excluded.append({"msg_pk": pk, "ts": ts, "reason": "上下文已达到字节限制"})
            break
        if archived:
            historical.append(pk)
        messages.append(
            {
                "msg_pk": pk,
                "ts": ts,
                "direction": direction,
                "kind": "TEXT" if kind == "TEXT" else "MEDIA",
                "text": text,
            }
        )
    if not messages:
        raise ValueError("ineligible input")
    return messages[::-1], {"historical": historical[::-1], "excluded": excluded[::-1]}


def history_info(db, msg_pk):
    """Return only keys and fixed reasons. The caller holds the same read snapshot as build."""
    return _window(db, msg_pk)[1]


def build(db, msg_pk, open_events):
    """Caller supplies only the still-open occurrences for this binding."""
    messages, _ = _window(db, msg_pk)
    events = [
        {k: event[k] for k in ("id", "kind", "phase", "due_ms", "proposed_ms")} for event in open_events
    ]
    return {"msg_pk": msg_pk, "messages": messages, "open_events": events}


def _clock(message):
    text = compact(message["text"])
    if re.search(
        r"凌晨|半夜|(?:晚上|今晚|明晚)(?:12|十二)|(?:点|时)(?!一起)[零一二两三四五六七八九十\d]"
        r"|之前说|上次|原来|不是|[几多少]点|一刻|三刻|左右|大约|约莫|大概",
        text,
    ):
        return None
    # Report names contain calendar characters without specifying a date.
    text = re.sub(r"(?<![0-9一二三四五六七八九十])(?:周报|日报|月报)", "报告", text)
    # The shared parser expects either a day period or a 24-hour clock.
    text = re.sub(
        r"(明晚|今晚|晚上|下午)(?=(?:1[3-9]|2[0-3])[:点时])",
        lambda m: "明天" if m[1] == "明晚" else "",
        text,
    )
    return deadline(text, message["ts"])


def extract(payload):
    """Run the dedicated Hermes adapter with only verified context and clock choices."""
    current = payload["messages"][-1]
    if not _body(current["kind"], current["text"]):
        return []
    messages = [
        {
            **m,
            "clock_ms": _clock(m),
            "local_time": datetime.fromtimestamp(m["ts"] / 1000, ZONE).isoformat(),
        }
        for m in payload["messages"]
    ]
    output = social_triage._rpc("social_extract.py", {**payload, "messages": messages})
    if set(output) != {"facts"}:
        raise ValueError("invalid fact envelope")
    return validate(payload, output["facts"])


_GAME = re.compile(r"游戏|开黑|开[一两几]?把|打[一两几]?把|王者|上号|吃鸡|双排|lol|原神|打[一两几]局")
_PLAY = re.compile(
    r"(?:[打玩]个?(?:游戏|王者(?:荣耀)?|lol|原神)|开黑|开[一两几]?把|打[一两几]?[把局]|上号|吃鸡|双排)"
    r"(?:吗|么|不|嘛|呗|吧|呀|啊|怎么样|好不好|行不行|来不来|可以吗)?[?!。~]*$"
)
_CONFLICT = re.compile(
    r"别|禁止|拒绝|不|没|取消|算了|直播|下架|新游|上线|停服|更新|维护|发布|预告|比赛|转播|视频|新闻|攻略"
    r"|假如|说|独自|自己|[他她]人|看你|提醒|通知|记得|为什么|怎么又|想知道"
)
_TIME_ONLY = re.compile(
    r"(?:那就|那|就|定在|时间是)?(?:今天|明天)?(?:今晚|明晚|上午|早上|下午|晚上|中午)?"
    r"(?:[一二两三四五六七八九十\d]{1,2}[点时]半?|\d{1,2}:\d{2})(?:吧|见|一起)?[?!。~]*"
)
_MEAL = re.compile(r"吃[个顿]?(?:饭|晚餐|火锅|烧烤)|聚餐|晚饭|午饭|早饭|约饭|吃点东西")
_MEETING = re.compile(r"开会|会议|答辩|讨论|集合|聚会|面试|一起去|见面|碰面|看电影|看展|约会")
_REQUEST = re.compile(r"麻烦|请|帮我|替我|给我|记得|别忘|能不能|方便|发我|需要你")
_ASK = re.compile(r"[?？]|吗|要不要|行不行|好不好|能不能|什么|几点|怎么|是不是")
_CANCEL = re.compile(r"取消|作废|算了|不约了|不打了|不玩了|不用了|不去了|别来了")
_DECLINE = re.compile(r"拒绝|不行|没空|没时间|没法|不了|不去|不玩|不打|不方便|不可以|不能|不想|不参加")
_UNCERTAIN = re.compile(
    r"不确定|不一定|不清楚|看情况|再说|再看|等会再|考虑|可能|也许|尽量|争取|大概|如果|要是|到时看|待定|再定|有空就"
)
_CHANGE = re.compile(r"改(?:到|成|为|期|天|下)|换(?:到|成|个时间)|延后|提前|推迟|晚一点")
_LATER = re.compile(r"(?:那就|那|先)?(?:改期|改天|换个时间|推迟|延后|晚一点)(?:吧|了)?[?。!~]*")
_COMPLETE = re.compile(
    r"(?:打|玩|吃|开|办|取|拿|写|做|发)完了|搞定了|完成了|已发|发给你了|已经到家|已办妥|结束了"
)
_YES = re.compile(
    r"^(?:嗯嗯|好[呀的啊嘞哒]?|行啊?|可以|没问题|当然|ok|同意|确认|定了|就这么定|我来|我去|我会|我马上|我一定)(?:[!.,~。]|$|我|就|那|的|啊|今晚|明晚)"
    r"|(?:(?:点半?|:\d\d|到时)见|不见不散|就来|准时到|一起玩|上号)[!。~]*$"
)


def _topic(text):
    if _GAME.search(text):
        return "game"
    if _MEAL.search(text):
        return "meal"
    matches = matchers(text)
    if "request_with_object" in matches or re.search(
        r"课件|资料|文件|文档|作业|表格|论文|笔记|照片|报告|ppt", text
    ):
        return "material"
    if "explicit_check_in" in matches or re.search(r"报平安|到家了|到家说", text):
        return "check_in"
    if "specific_errand" in matches or re.search(r"取快递|取包裹|买药|接我", text):
        return "errand"
    if _MEETING.search(text):
        return "meeting"
    return None


def _response(text):
    if _UNCERTAIN.search(text):
        return "tentative"
    if _CHANGE.search(text):
        return "reschedule"
    if _ASK.search(text):
        return None
    if _CANCEL.search(text):
        return "cancelled"
    if _DECLINE.search(text):
        return "declined"
    if _COMPLETE.search(text):
        return "completed"
    if _YES.search(text) and not re.search(
        r"但|不过|除非|没|不|别|说|代[你他她]|可能|再|看下|等等",
        text.replace("没问题", "").replace("不见不散", ""),
    ):
        return "accepted"
    return None


def _target(event):
    if event:
        if event["phase"] == "reschedule":
            return event["proposed_ms"]
        return event["proposed_ms"] or event["due_ms"]
    return None


def _invitation(text):
    """A game topic and a clock alone are never evidence of an invitation."""
    clean = re.sub(r"要不要|来不来|好不好|行不行|不[?！!。~]*$", "", text)
    return bool(
        _PLAY.search(text)
        and re.search(r"一起|咱们|来|约|要不要|[?吗么嘛呗吧]|不$", text)
        and not (_CONFLICT.search(clean) or _UNCERTAIN.search(text) or _MEAL.search(text))
    )


def _prior_invitation(messages):
    """Stop at a topic change, even if the new message repeats the same clock."""
    for m in reversed(messages[:-1]):
        if m["direction"] != "peer":
            continue
        text = compact(_body(m["kind"], m["text"]))
        if _invitation(text):
            return m["msg_pk"]
        if not (
            re.fullmatch(r"在吗[?~]*", text)
            or _LATER.fullmatch(text)
            or _TIME_ONLY.fullmatch(_CHANGE.sub("", text, count=1))
        ):
            break
    return None


def _game_evidence(messages, event, phase):
    """Bind every route into a game commitment to a positive game invitation."""
    current = messages[-1]
    text = compact(current["text"])
    if phase == "mention":
        if not _GAME.search(text):
            raise ValueError("unrelated game mention")
        return None
    if phase == "proposed" and _invitation(text):
        return current["msg_pk"]
    if phase in ("completed", "cancelled", "declined"):
        return None
    prior = _prior_invitation(messages)
    if (
        not prior
        or not event
        or event["phase"] not in ("proposed", "accepted", "reschedule", "tentative")
    ):
        raise ValueError("missing game invitation")
    if phase == "proposed":
        if (
            current["direction"] != "peer"
            or not _TIME_ONLY.fullmatch(text)
            or not _clock(current)
            or _target(event) not in (None, _clock(current))
        ):
            raise ValueError("unrelated time supplement")
    elif phase == "reschedule":
        counter = (
            current["direction"] == "owner"
            and _response(text) == "accepted"
            and _clock(current)
            and _clock(current) != _target(event)
        )
        if (
            not counter
            and not _LATER.fullmatch(text)
            and not (
                _CHANGE.search(text)
                and (_TIME_ONLY.fullmatch(_CHANGE.sub("", text, count=1)) or _invitation(text))
            )
        ):
            raise ValueError("unrelated time change")
    elif phase == "tentative":
        if _response(text) != "tentative" or _topic(text) not in (None, "game"):
            raise ValueError("unrelated uncertain response")
    elif phase != "accepted" or _MEAL.search(text) or (_GAME.search(text) and not _PLAY.search(text)):
        raise ValueError("unrelated game response")
    return prior


def _check_acceptance(messages, events, event):
    """An assent can inherit a time, but must not contradict the offer."""
    current = messages[-1]
    text = compact(current["text"])
    topic, when = _topic(text), _target(event)
    if len([e for e in events if not topic or e["kind"] == topic]) != 1 or (
        topic and topic != event["kind"]
    ):
        raise ValueError("ambiguous assent")
    observed = _clock(current)
    if observed is not None and when and observed != when:
        raise ValueError("counterproposal")
    if not observed and re.search(
        r"(?:[一二两三四五六七八九十\d][点时]|:\d{2}|[今明后]天|周|星期|明晚|今晚)", text
    ):
        # Bare ‘八点见’ can echo a known 20:00 proposal. Never transform
        # ‘九点见’ or a date correction into confirmation of that proposal.
        if not when or re.search(r"周|星期|明晚|[今明后]天|今晚|下午|晚上|上午|早上", text):
            raise ValueError("unresolved date")
        local = datetime.fromtimestamp(when / 1000, ZONE)
        period = "晚上" if local.hour >= 12 else "上午"
        qualified = re.sub(r"([一二两三四五六七八九十\d]{1,2}[点时])", period + r"\1", text)
        if deadline(qualified, int(local.replace(hour=0, minute=0).timestamp() * 1000)) != when:
            raise ValueError("unresolved time")
    if not topic and not observed:
        previous = next((m for m in reversed(messages[:-1]) if m["direction"] == "peer"), None)
        if not previous or (
            _topic(compact(previous["text"])) != event["kind"]
            and not (when and _clock(previous) == when)
        ):
            raise ValueError("unrelated antecedent")


def validate(payload, facts):
    """Reject the entire answer if its source, phase, references or time are unsafe."""
    messages = {m["msg_pk"]: m for m in payload["messages"]}
    current = payload["messages"][-1]
    pk = payload["msg_pk"]
    events = {e["id"]: e for e in payload["open_events"]}
    if type(facts) is not list or len(facts) > 4 or current["msg_pk"] != pk:
        raise ValueError("invalid facts")
    text = compact(_body(current["kind"], current["text"]))
    seen = set()
    result = []
    for fact in facts:
        if type(fact) is not dict or set(fact) != FIELDS or not text:
            raise ValueError("invalid fact")
        kind, phase, ref, due, evidence = (
            fact[k] for k in ("kind", "phase", "ref", "due_ms", "evidence")
        )
        if (
            kind not in KINDS
            or phase not in PHASES
            or (
                ref is not None
                and (type(ref) is not int or ref not in events or events[ref]["kind"] != kind)
            )
            or (kind, ref) in seen
            or type(evidence) is not list
            or not 1 <= len(evidence) <= 20
            or any(type(i) is not int or i not in messages or not messages[i]["text"] for i in evidence)
            or pk not in evidence
            or len(set(evidence)) != len(evidence)
        ):
            raise ValueError("invalid evidence or reference")
        seen.add((kind, ref))
        event = events.get(ref)
        if kind == "game":
            invitation = _game_evidence(payload["messages"], event, phase)
            if invitation and invitation not in evidence:
                evidence = [invitation, *evidence]
        if phase in ("accepted", "completed") and current["direction"] != "owner":
            raise ValueError("missing owner response")
        if phase in ("accepted", "completed", "declined", "cancelled") and _response(text) != phase:
            raise ValueError("unclear response")
        if phase in ("accepted", "completed", "declined", "cancelled", "reschedule") and not event:
            raise ValueError("missing occurrence")
        if phase == "accepted":
            _check_acceptance(payload["messages"], events.values(), event)
        if phase in ("completed", "declined", "cancelled", "reschedule"):
            topic = _topic(text)
            if (topic and topic != kind) or len(
                [e for e in events.values() if not topic or e["kind"] == topic]
            ) != 1:
                raise ValueError("ambiguous change")
        if due is not None:
            observed = _clock(current)
            source = observed or (_target(event) if phase == "accepted" else None)
            if type(due) is not int or due <= current["ts"] or due != source:
                raise ValueError("unsupported time")
        result.append({**fact, "evidence": [i for i in messages if i in evidence]})
    return result


def fallback(payload):
    """High-precision simulation and local fallback. Ambiguity leaves existing events alone."""
    current = payload["messages"][-1]
    text = compact(_body(current["kind"], current["text"]))
    if not text:
        return []
    kind = _topic(text)
    due = _clock(current)
    response = _response(text)
    candidates = [e for e in payload["open_events"] if not kind or e["kind"] == kind]
    event = candidates[0] if len(candidates) == 1 else None
    if not kind and event and (response or due):
        kind = event["kind"]
    if not kind and (_ASK.search(text) or "direct_question" in matchers(text)):
        kind = "question"
    if not kind:
        return []
    if response and event:
        phase = response
        if phase == "accepted":
            if current["direction"] != "owner":
                return []
            if due and _target(event) and due != _target(event):
                phase = "reschedule"
            elif _target(event) and _target(event) > current["ts"]:
                due = _target(event)
    elif response in ("cancelled", "declined", "completed", "reschedule"):
        return []
    elif response == "tentative":
        phase = "tentative"
    elif kind in ("material", "errand", "check_in", "question") and (
        _REQUEST.search(text) or _ASK.search(text) or kind == "check_in"
    ):
        phase = "requested"
    elif due or _ASK.search(text) or _invitation(text) or re.search(r"一起|来不来|约|走吧|要不要", text):
        phase = "proposed"
    else:
        phase = "mention"
    if (
        kind == "game"
        and _GAME.search(text)
        and not _invitation(text)
        and (not event or phase == "proposed")
    ):
        phase, due = "mention", None
    if event and phase == "proposed" and due and _target(event) and due != _target(event):
        event = None  # another dated invitation may legitimately be a new occurrence
    evidence = [current["msg_pk"]]
    if event:
        for previous in payload["messages"][-2::-1]:
            if _topic(compact(previous["text"])) == kind:
                evidence.insert(0, previous["msg_pk"])
                break
    fact = {
        "kind": kind,
        "phase": phase,
        "ref": event["id"] if event else None,
        "due_ms": due,
        "evidence": evidence,
    }
    try:
        return validate(payload, [fact])
    except ValueError:
        return []
