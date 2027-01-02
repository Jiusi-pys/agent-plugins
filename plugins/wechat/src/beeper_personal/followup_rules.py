"""Small, conservative rules for Chinese personal conversations. No remote inference."""

import re
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .archive_schema import TRIAGE_GROUPS

ZONE = ZoneInfo("Asia/Shanghai")
MINUTE = 60_000
EPISODE_GAP = 45 * MINUTE
BURST = 90_000
TRIAGE_EXCLUSIONS = frozenset(TRIAGE_GROUPS)
PLANNING_RELATIONS = frozenset({"family", "partner"})


RELATIONS = ("classmate", "family", "partner", "friend", "close_friend", "leader", *TRIAGE_GROUPS)
STRANGER_COMPATIBLE = frozenset({"silent"})


def validate_tags(tags):
    if not tags.intersection(RELATIONS):
        raise ValueError("请至少选择一种联系人关系")
    if "stranger" in tags and tags - {"stranger"} - STRANGER_COMPATIBLE:
        raise ValueError("陌生人只能与静默同时选择。请移除陌生人或清除其他关系及分组。")


def resolve_intake(tags):
    """Evaluate the complete tag set, independent of edit order or duplicates."""
    if not TRIAGE_EXCLUSIONS.isdisjoint(tags):
        return "excluded"
    return "notify_only" if PLANNING_RELATIONS.isdisjoint(tags) else "planning"


def intake_mode(db, person_id):
    tags = {r[0] for r in db.execute("SELECT tag_id FROM person_tags WHERE person_id=?", (person_id,))}
    return resolve_intake(tags)


def triage_excluded(db, person_id):
    return intake_mode(db, person_id) == "excluded"


_QUESTION = re.compile(
    r"[?]|(?:吗|么|行不行|好不好|对不对|是不是|可不可以|能不能)[!。~]*$|怎么|几点|什么时候|在哪里|在哪儿|有没有|是否|要不要"
)
_REQUEST = re.compile(r"请|麻烦|帮|记得|能|可以|方便|能否|一下|给我|别忘|能不能|可否|需要你")
_MATERIAL = re.compile(
    r"数据|资料|文[档件]|作业|论文|报告|附件|清单|课件|讲义|笔记|照片|表格|链接|ppt|pdf"
)
_TRANSFER = re.compile(r"发|交|传|给|分享|同步|补")
_PLAN = re.compile(
    r"一起|见面|约|安排|讨论|参加|出发|吃饭|晚饭|午饭|电影|改到|改成|改期|见个面|有空|订位"
)
_ARRIVAL = re.compile(
    r"(?:到|回).{0,18}(?:说一声|告诉我|回我|报平安|报个平安|发个消息|跟我说|联系我|打电话|通知我)"
)
_ERRAND = re.compile(r"票|快递|包裹|买|取|拿|带|查|接人|接我|帮忙办|预约|订位|寄|缴费|药")
_IGNORE = re.compile(r"^(?:自动回复|\[自动回复\]|【自动回复】|系统消息|发送失败|\[发送失败\]|转发[:：])")
_UNCERTAIN = re.compile(
    r"不确定|不一定|尽量|试试|看情况|再说|再看|考虑|可能|也许|争取|回头看|大概|看能否|应该|如果|要是|有空|看能不能"
)
_DECLINE = re.compile(
    r"(?:不行|不能|不可以|没空|不方便|来不了|去不了|不用了|没时间|做不到|不去|发不了)[。!~]*$"
)
_AFFIRM = re.compile(
    r"(?:好(?:的|呀|啊|哒|嘞)?|没问题|行|行啊|可以|当然可以|同意|确认|是的|对|ok)[。!~]*$"
)
_PROMISE = re.compile(r"^(?:好[的啊]?[,!。]?)?(?:我|一定|保证|马上|稍后|等下|等会|待会)")
_VERBS = {
    "material_request": re.compile(
        r"(?:发|传|交|分享|同步|补)(?:送|到|给你|给大家|过去|过来|一下|上去)?"
        r"(?:实验数据|数据|资料|文[档件]|作业|论文|报告|图片|照片|表格|链接|ppt|pdf)?[。!~]*$"
    ),
    "check_in": re.compile(r"(?:说一声|告诉你|报平安|报个平安|联系你|通知你|回你|打电话)[。!~]*$"),
    "errand_request": re.compile(
        r"(?:取|拿|查|订|买|看看|带|接|寄|缴|办)(?:一下|一张)?(?:车票|机票|票|快递|包裹|药|你)?[。!~]*$"
    ),
}


def compact(text):
    return "".join(unicodedata.normalize("NFKC", text or "").lower().split())


def matchers(text):
    """Match condition names, never handler names or arbitrary expressions from a message."""
    text = compact(text)
    if not text or _IGNORE.search(text):
        return set()
    question = bool(_QUESTION.search(text))
    request = question or bool(_REQUEST.search(text))
    result = set()
    if question:
        result.add("direct_question")
    if request and _MATERIAL.search(text) and _TRANSFER.search(text):
        result.add("request_with_object")
    if _PLAN.search(text) and request:
        result.add("invitation_or_change")
    if _ARRIVAL.search(text):
        result.add("explicit_check_in")
    if _ERRAND.search(text) and _REQUEST.search(text):
        result.add("specific_errand")
    return result


def answer(text, event_id):
    """Only a clear response to a single adjacent question may close it."""
    text = compact(text)
    if not text or _IGNORE.search(text) or _QUESTION.search(text):
        return None
    if _UNCERTAIN.search(text):
        return "ambiguous"
    if _DECLINE.fullmatch(text):
        return "decline"
    if _AFFIRM.fullmatch(text):
        return "affirm"
    verb = _VERBS.get(event_id)
    if verb and _PROMISE.search(text) and verb.search(text):
        if re.search(
            r"不|没|了|已经|刚才|正在|上次|昨天|我之前|别|忘|拒绝|失败|无法|等你|说过|让你", text
        ):
            return "ambiguous"
        if event_id == "material_request" and "出发" in text:
            return None
        return "commit"
    return None


_HOUR_WORDS = dict(zip("零一二三四五六七八九十", range(11)))
_HOUR_WORDS.update({"两": 2, "十一": 11, "十二": 12})
_TIME = re.compile(
    r"(?<![0-9])(?P<period>上午|下午|晚上|早上|中午|今晚|明晚)?"
    r"(?P<hour>[0-9]{1,2}|十[一二]|[一二三四五六七八九十两])"
    r"(?:(?:点|时)(?P<half>半)?|:(?P<minutes>[0-9]{2}))(?![0-9])"
)


def deadline(text, ts):
    """Explicit future local clock only. Do not guess dates, AM/PM, or relative time."""
    text = compact(text)
    found = list(_TIME.finditer(text))
    if len(found) != 1 or re.search(r"周|星期|礼拜|后天|昨天|月|号|日|下课|下班|[0-9][-/.][0-9]", text):
        return None
    match = found[0]
    period, hour, half, minutes = match.groups()
    h = int(hour) if hour.isdecimal() else _HOUR_WORDS[hour]
    m = int(minutes or (30 if half else 0))
    if not period and h <= 12 and minutes is None:
        return None
    if (period and not 1 <= h <= 12) or h > 23 or m > 59:
        return None
    if period in ("下午", "晚上", "今晚", "明晚", "中午") and h < 12:
        if period == "中午" and h > 2:
            return None
        h += 12
    date = datetime.fromtimestamp(ts / 1000, ZONE)
    if "明天" in text or "明晚" in text:
        date += timedelta(days=1)
    when = int(date.replace(hour=h, minute=m, second=0, microsecond=0).timestamp() * 1000)
    return when if when > ts else None


def quiet_until(now_ms):
    local = datetime.fromtimestamp(now_ms / 1000, ZONE)
    if 8 <= local.hour < 23:
        return None
    morning = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if local.hour >= 23:
        morning += timedelta(days=1)
    return int(morning.timestamp() * 1000)
