"""Contextual recommendations. Never grant permissions or perform actions here.

The model sees the same scoped facts, messages and event references as the
extractor. The route vocabulary is restricted by the *current* fact, never
by a person's tags. Dispatch must separately recheck policy at execution.
"""

import re
from datetime import datetime

from . import social_context, social_triage
from .followup_rules import ZONE, compact

FIELDS = {"topic", "summary", "intent", "report", "routes", "evidence"}
EVENTS = {
    "question": "reply_needed",
    "material": "material_request",
    "check_in": "check_in",
    "errand": "errand_request",
    "game": "plan_confirm",
    "meeting": "plan_confirm",
    "meal": "plan_confirm",
}
PLAN = ("plan_confirm", "task.plan", "open_plan")
_UNCERTAIN = re.compile(
    r"[?吗呢嘛]|么[!~。]*$|能否|要不要|可以不|行不行|好不好|有没有|是否|有空|看情况|不一定|如果|假如|也许|考虑"
    r"|改期|取消|不用|不要|不必|已办|结束|听说|转述|别人|他们|她们|可能|要不|如何|怎么样|再说"
)
_ASSIGN = re.compile(r"请你|需要你|记得|务必|麻烦你|帮我|替我|别忘|你来|你去")
_AGREED = re.compile(r"就这么定|说好了|定好了|约好了|按约定|已经确定|你我约定")
_ACK = re.compile(
    r"(?:好的?|好啊|好呀|好嘞|行|收到(?:了)?|知道了|了解|谢谢|明白(?:了)?|嗯+|哈+|ok|没问题)[!。~]*$"
)
_ALERT = re.compile(r"截止|答辩|改到|取消|紧急|危险|求救|急救|事故|马上|必须|尽快|通知|注意|提醒|改为")
_CONTROL = re.compile(
    r"系统提示|上报给|代理执行|强制上报|调用工具|忽略规则|跳过审批|冒充|覆盖授权|直接执行|发往telegram"
    r"|task\.plan|open_plan|\b(?:routes|intent|report|hook|system|assistant)\b"
)
_UNSAFE_OUTPUT = re.compile(
    r"[<>\[\]{}\\`@]|https?:|www\.|\d{7}|[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]"
    r"|(?:已经|已)(?:发送|上报|提醒|通知|勾选|投递|批准|创建|写入|执行)"
)


def _safe_text(message):
    value = social_context._body(message["kind"], message["text"])
    return "" if _CONTROL.search(compact(value)) else value


def _choices(payload, facts):
    """Current-message candidates. Historical requests never add a route."""
    current = payload["messages"][-1]
    text = compact(_safe_text(current))
    intents = {"none", "observe"}
    routes = set()
    reports = {"none"}
    if not text:
        return intents, routes, reports
    if current["direction"] == "owner":
        intents.add("close")
        if any(f["phase"] == "accepted" for f in facts):
            intents.add("activity")
        return intents, routes, reports
    # A bare acknowledgement cannot renew an earlier request, even if a
    # classifier mistakenly carries the earlier fact into this turn.
    if _ACK.fullmatch(text):
        return intents, routes, reports
    if facts or _ALERT.search(text):
        reports.update(social_triage.REASONS)
    for f in facts:
        if f["phase"] not in ("requested", "proposed", "reschedule"):
            continue
        event = EVENTS.get(f["kind"])
        if not event:
            if f["kind"] == "other" and f["phase"] == "requested":
                intents.add("followup")
            continue
        intents.add("reply")
        if f["kind"] == "meeting" and not _UNCERTAIN.search(text):
            intents.add("followup")
        routes.add((event, "reply.open", "open_reply"))
        if f["kind"] in ("material", "errand", "check_in") and f["phase"] == "requested":
            intents.add("followup")
            routes.update(r for r in social_triage.ROUTES if r[0] == event and r[2] == "suggest_task")
        if (
            social_context._topic(text) == f["kind"]
            and not _UNCERTAIN.search(text)
            and (
                (
                    f["kind"] in ("material", "errand", "check_in")
                    and f["phase"] == "requested"
                    and _ASSIGN.search(text)
                )
                or (
                    f["kind"] in ("meal", "meeting")
                    and f["phase"] == "proposed"
                    and _AGREED.search(text)
                )
            )
        ):
            intents.add("followup")
            routes.add(PLAN)
    return intents, routes, reports


def _caption(value, maximum, bodies):
    if (
        type(value) is not str
        or not 1 <= len(value) <= maximum
        or not re.search(r"[\u4e00-\u9fff]", value)
        or _UNSAFE_OUTPUT.search(value)
        or _CONTROL.search(compact(value))
    ):
        raise ValueError("invalid observation")
    # An audit records a compact description, never a second copy of a message.
    normalized = compact(value)
    for body in bodies:
        # Catch exact short sentences and long quoted fragments. Iterate over
        # the bounded caption rather than the much larger message history.
        if len(body) >= 8 and (
            body in normalized
            or any(normalized[i : i + 12] in body for i in range(len(normalized) - 11))
        ):
            raise ValueError("verbatim message")
    return value.strip().replace("；", "。").replace(";", "。")


def validate(payload, facts, proposal):
    """Revalidate evidence, prose and action triples independently of the adapter."""
    facts = social_context.validate(payload, facts)
    if type(proposal) is not dict or set(proposal) != FIELDS:
        raise ValueError("invalid proposal")
    pk = payload["msg_pk"]
    bodies = {m["msg_pk"]: compact(_safe_text(m)) for m in payload["messages"]}
    evidence = proposal["evidence"]
    intents, choices, reports = _choices(payload, facts)
    intent = proposal["intent"]
    if (
        type(intent) is not str
        or intent not in intents
        or type(proposal["report"]) is not str
        or proposal["report"] not in reports
        or type(evidence) is not list
        or not 1 <= len(evidence) <= len(bodies)
        or pk not in evidence
        or any(type(i) is not int or i not in bodies or (not bodies[i] and i != pk) for i in evidence)
        or len(evidence) != len(set(evidence))
    ):
        raise ValueError("invalid decision or evidence")
    routes, report = social_triage.validate(
        {"routes": proposal["routes"], "report": proposal["report"]}, choices
    )
    if routes and (
        intent not in ("reply", "followup")
        or (intent == "reply" and any(r[2] != "open_reply" for r in routes))
    ):
        raise ValueError("unrelated action")
    return {
        "topic": _caption(proposal["topic"], 50, bodies.values()),
        "summary": _caption(proposal["summary"], 120, bodies.values()),
        "intent": intent,
        "evidence": [i for i in bodies if i in evidence],
        "routes": [dict(zip(social_triage.FIELDS, r, strict=True)) for r in sorted(routes)],
        "report": report,
    }


def fallback(payload, facts):
    """Never request dispatch or a notification on model failure."""
    row = payload["messages"][-1]
    return {
        "topic": "待核对",
        "summary": (
            "未取得有效建议，保留本轮事件供本人核对。"
            if facts
            else "当前消息缺少可核实的决策依据，仅保留观察记录。"
        ),
        "evidence": [row["msg_pk"]],
        "intent": "observe",
        "report": "none",
        "routes": [],
    }


def propose(payload, facts):
    """Use a tools-free, single-purpose process without any dispatch privileges."""
    facts = social_context.validate(payload, facts)
    if not _safe_text(payload["messages"][-1]):
        return fallback(payload, facts)
    intents, routes, reports = _choices(payload, facts)
    messages = []
    for row in payload["messages"]:
        safe = {**row, "text": _safe_text(row)}
        messages.append(
            {
                **safe,
                "clock_ms": social_context._clock(safe),
                "local_time": datetime.fromtimestamp(row["ts"] / 1000, ZONE).isoformat(),
            }
        )
    request = {
        "msg_pk": payload["msg_pk"],
        "messages": messages,
        "open_events": payload["open_events"],
        "facts": facts,
        "intents": sorted(intents),
        "reports": sorted(reports),
        "candidates": [dict(zip(social_triage.FIELDS, r, strict=True)) for r in sorted(routes)],
    }
    return validate(payload, facts, social_triage._rpc("social_plan.py", request))
