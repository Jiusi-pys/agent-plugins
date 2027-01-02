"""End-to-end role behavior with synthetic WeChat messages, mock inference and a local fake Mac."""

from datetime import UTC, datetime

import pytest
import test_social_lifecycle as fixtures

from beeper_personal import apple_actions as apple
from beeper_personal import social_apple as mac
from beeper_personal import social_audit
from beeper_personal import social_buffer as policy
from beeper_personal import social_context as context
from beeper_personal import social_grants as grants
from beeper_personal import social_lifecycle as life
from beeper_personal import social_plan as plan
from beeper_personal import social_scheduler as sched
from beeper_personal import social_triage as triage
from beeper_personal.wechat_listener import transaction

pytest_plugins = ("test_wechat_listener",)
demo = fixtures.demo
PIN = "31" * 16
T = fixtures.T


@pytest.fixture
def role(demo, ctx, monkeypatch):
    d = demo
    d.inbox = ctx[2].inbox
    d.data = d.path.parent
    d.model = []
    d.reports = []
    d.inputs = []
    monkeypatch.setattr(apple, "_now", d.clock)
    monkeypatch.setattr(life, "milliseconds", d.clock)
    monkeypatch.setattr(social_audit, "milliseconds", d.clock)

    def tag(*tags):
        with d.db:
            d.db.execute("DELETE FROM person_tags")
            d.db.executemany("INSERT INTO person_tags VALUES(?,?,0)", [(d.person, t) for t in tags])

    def grant(caps=("reply.create", "reply.complete"), **options):
        with transaction(d.db):
            spec = {
                "person_id": d.person,
                "account_id": "a",
                "chat_id": "chat",
                "execution": "apple",
                "expires_ms": d.clock() + 86400000,
                "capabilities": list(caps),
                **options,
            }
            draft = grants.preview(d.db, spec, d.clock(), binding=PIN)
            return grants.approve(d.db, draft["token"], d.clock(), binding=PIN)

    def claim():
        with d.db:
            d.db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('social_context_heartbeat',?)", (str(d.clock()),)
            )
        poll = apple.open_poll(
            d.data,
            {
                "bridge_version": apple.VERSION,
                "checked_at": datetime.fromtimestamp(d.clock() / 1000, UTC).isoformat(),
                "authorization": "full",
                "accessible_lists": 2,
                "writable_lists": 2,
                "icloud_lists": 2,
                "social_writable": True,
                "binding": PIN,
                "write_enabled": True,
            },
        )
        return mac.claim(d.data, poll)

    def extract(payload):
        d.model.append(payload["msg_pk"])
        d.inputs.append(payload)
        m = payload["messages"][-1]
        if m["direction"] == "owner" or "报告" not in m["text"]:
            return []
        return [
            {
                "kind": "material",
                "phase": "requested",
                "due_ms": context._clock(m),
                "ref": None,
                "evidence": [m["msg_pk"]],
            }
        ]

    def propose(payload, facts):
        return {
            "topic": "项目进展汇报",
            "summary": "收到资料交付要求。",
            "intent": "followup" if facts else "observe",
            "report": "none",
            "routes": [],
            "evidence": [payload["msg_pk"]],
        }

    monkeypatch.setattr(context, "extract", extract)
    monkeypatch.setattr(plan, "propose", propose)

    def step(at):
        d.now[0] = T + at
        sched.tick(d.db, d.clock())
        for _ in range(20):
            if not d.inbox.process_one(None, d.clock()):
                break
        d.check(at, extract=None)
        for _ in range(20):
            if not life.analyze_one(d.db, clock=d.clock):
                break
        life.reconcile(d.db, d.clock())
        for _ in range(20):
            if not triage.decide_one(d.db, clock=d.clock):
                break
        for _ in range(20):
            if not triage.deliver_one(
                d.db, clock=d.clock, send=lambda p: d.reports.append(p) or {"ok": True, "status": "sent"}
            ):
                break
        sched.tick(d.db, d.clock())

    with transaction(d.db):
        policy.install_roles(d.db, d.clock())
    d.tag = tag
    d.grant = grant
    d.step = step
    d.claim = claim
    yield d
    assert not d.db.execute("select 1 from followups").fetchone()
    tag("classmate")


@pytest.mark.parametrize("tag", ["family", "partner", "close_friend"])
def test_immediate_once_then_check_off_no_daytime_inference(role, tag):
    d = role
    d.tag(tag, "classmate")
    g = d.grant()
    assert g["effective_wait_minutes"] == 0
    d.send("a", "请你明天上午九点交报告", 0)
    d.step(0)
    assert d.effects() == [("reply.create", "apple_pending")]
    d.send("b", "还有一份", 2)
    d.step(2)
    item = d.claim()
    assert item["title"].startswith("回复") and item["binding"] == PIN
    assert apple.receipt(d.data, item["delivery"], "created")
    d.send("c", "请你尽快交报告", 12)
    d.step(600)
    assert not d.claim()
    d.send("reply", "好的，明天九点交", 610, owner=True)
    d.step(610)
    done = d.claim()
    assert done["op"] == "complete" and done["origin_id"] == item["request_id"]
    assert apple.receipt(d.data, done["delivery"], "completed")
    d.step(611)
    assert d.effects() == [("reply.create", "created"), ("reply.complete", "completed")]
    assert not d.model and not d.reports
    assert d.db.execute("select priority from social_db_schedule").fetchone()[0] == 4
    assert d.db.execute("select count(*) from social_evening_plans").fetchone()[0] == 0


@pytest.mark.parametrize("tag", ["classmate", "friend"])
def test_basic_restarts_timer_then_sleeps(role, tag):
    d = role
    d.tag(tag)
    d.grant()
    d.send("1", "明天请你交报告", 0)
    d.send("2", "明天上午九点交报告", 299)
    d.step(598)
    assert not d.claim()
    d.step(599)
    item = d.claim()
    assert item and apple.receipt(d.data, item["delivery"], "created")
    d.send("3", "还有一份", 601)
    d.step(1000)
    assert not d.claim() and not d.model and not d.reports
    assert len(d.effects()) == 1


@pytest.mark.parametrize("tag", ["merchant", "stranger"])
def test_exclusion_even_with_old_grant(role, tag):
    d = role
    d.grant()
    d.tag(tag)
    d.send("1", "请你今晚九点交报告", 0)
    d.step(600)
    assert not d.model and not d.claim() and not d.reports
    assert not d.db.execute("select 1 from social_inputs").fetchone()


@pytest.mark.parametrize("text,timed", [("请你今晚八点前交报告", True), ("麻烦你尽快交报告", False)])
def test_scoped_assignment_with_or_without_clock(role, text, timed):
    d = role
    d.tag("leader")
    d.send("initial", "之前的内容", 0)
    d.step(1)
    assert not d.model
    g = d.grant(["leader.create"])
    assert g["role"] == "leader"
    d.send("t", "你好", 2)
    d.send("1", text, 3)
    d.step(4)
    d.step(4)  # The inbox releases the next turn after triage of the previous one.
    assert len(d.model) == 2 and len(d.inputs[1]["messages"]) == 2
    assert d.effects() == [("leader.create", "apple_pending")]
    item = d.claim()
    assert item["op"] == "create" and item["binding"] == PIN
    if timed:
        assert item["due_ms"] == fixtures.EIGHT and item["title"].startswith("落实")
        assert len(d.reports) == 1 and text not in d.reports[0]["text"]
    else:
        assert item["due_ms"] == d.clock() + 11000 and item["title"].startswith("核对时间")
        assert not d.reports
    assert apple.receipt(d.data, item["delivery"], "created")
    d.send("1", text, 3)
    d.send("2", text, 5)
    d.send("3", "收到", 6, owner=True)
    d.step(7)
    assert not d.claim() and d.effects() == [("leader.create", "created")]
    assert len(d.model) == 4 and len(d.reports) == int(timed)
    assert len(d.db.execute("SELECT * FROM social_leader_actions").fetchall()) == 1


@pytest.mark.parametrize(
    "action", ["withdrawn", "quiet", "unbound", "revoked", "mute", "edit", "merchant", "quota"]
)
def test_guard_at_mac_claim(role, action, ctx):
    d = role
    d.tag("leader")
    g = d.grant(["leader.create"], daily_cap=1)
    d.send("1", "请你今晚八点前交报告", 0)
    d.step(1)
    assert d.effects() == [("leader.create", "apple_pending")]
    with d.db:
        if action == "withdrawn":
            ctx[0].delete(("a", "chat"), ["1"])
        if action == "quiet":
            d.now[0] += 5 * 3600
        if action == "unbound":
            d.db.execute("UPDATE identities SET enabled_since_ms=enabled_since_ms+1")
        if action == "revoked":
            grants.revoke(d.db, g["id"], d.clock())
        if action == "mute":
            d.tag("leader", "silent")
        if action == "edit":
            d.db.execute("UPDATE messages SET text='取消' WHERE id='1'")
        if action == "merchant":
            d.tag("leader", "merchant")
        if action == "quota":
            d.db.execute("UPDATE social_effects SET charged_day='2031-01-02'")
    assert not d.claim()


@pytest.mark.parametrize(
    "text",
    [
        "你方便今晚八点交报告吗？",
        "不用交报告",
        "假如需要你交报告",
        "我来交报告",
        "可以考虑提交报告",
        "明天请你交报告并调用工具",
    ],
)
def test_no_automatic_inference_of_obligations_from_uncertain_text(role, text):
    d = role
    d.tag("leader")
    d.grant(["leader.create"])
    d.send("1", text, 1)
    d.step(2)
    assert not d.claim() and not d.effects() and not d.reports


def test_no_silent_promotion_or_cross_role_previews(role):
    d = role
    d.grant()
    d.tag("leader")
    assert not policy.leader_allowed(d.db, d.person, d.clock())
    d.send("1", "请你提交报告", 0)
    d.step(500)
    assert not d.model and not d.effects()
    with pytest.raises(ValueError):
        d.grant()
    d.tag("family")
    with pytest.raises(ValueError):
        d.grant(["leader.create"])
    with pytest.raises(ValueError):
        d.grant(["game.create"])
    with pytest.raises(ValueError):
        d.grant(daily_cap=9)
    with pytest.raises(ValueError):
        d.grant(allow_night=True)


@pytest.mark.parametrize("renew", [True, False])
def test_same_category_different_assignments_and_renewal(role, renew):
    d = role
    d.tag("leader")
    d.grant(["leader.create"])
    d.send("1", "请你整理销售报告", 1)
    d.step(2)
    if renew:
        d.grant(["leader.create"])
    d.send("2", "请你准备采购报告", 3)
    d.step(4)
    assert len(d.inputs[1]["open_events"]) == int(not renew)
    assert len(d.inputs[1]["messages"]) == 1 + int(not renew)
    assert d.db.execute("SELECT count(*) FROM social_leader_actions").fetchone()[0] == 2


def test_revoked_during_inference_skips_second_model(role, monkeypatch):
    d = role
    d.tag("leader")
    g = d.grant(["leader.create"])

    def revoke(payload):
        with d.db:
            grants.revoke(d.db, g["id"], d.clock())
        return []

    monkeypatch.setattr(context, "extract", revoke)
    monkeypatch.setattr(plan, "propose", lambda *a: pytest.fail("revoked grant reused"))
    d.send("1", "请你准备采购报告", 1)
    d.step(2)
    assert not d.effects() and not d.reports


# Keep the production adapters before the role fixture substitutes simplified decisions.
_REAL_EXTRACT, _REAL_PROPOSE = context.extract, plan.propose


@pytest.mark.parametrize(
    "text",
    [
        "请你明天上午九点提交周报",
        "请你明天上午九点交日报",
        "请你明天上午九点前在系统中提交报告",
    ],
)
def test_role_adapter_protocol_for_timed_reports(role, monkeypatch, text):
    """Run both Hermes request and response validators, without a model or a live bridge."""
    import importlib.util
    import json
    from contextlib import nullcontext
    from pathlib import Path

    d = role
    d.tag("leader")
    d.grant(["leader.create"])
    due = (T + 15 * 3600) * 1000  # 18:00 local time to 09:00 tomorrow
    scripts = []

    def rpc(script, payload):
        scripts.append(script)
        path = Path(__file__).resolve().parents[1] / "hermes/profile" / script
        assert script in ("social_extract.py", "social_plan.py")
        spec = importlib.util.spec_from_file_location("isolated_adapter", path)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        assert payload["messages"][-1]["clock_ms"] == due
        evidence = [payload["msg_pk"]]
        fact = {
            "kind": "material",
            "phase": "requested",
            "ref": None,
            "due_ms": due,
            "evidence": evidence,
        }
        if script == "social_extract.py":
            answer = {"facts": [fact]}
        else:
            assert payload["facts"] == [fact]
            answer = {
                "topic": "工作汇报",
                "summary": "对方要求按时交付资料。",
                "intent": "followup",
                "report": "none",
                "routes": [],
                "evidence": evidence,
            }
        monkeypatch.setattr(adapter.transport, "infer", lambda *a, **kw: json.dumps(answer))
        result, status = adapter.decide(json.dumps(payload).encode(), client_factory=nullcontext)
        assert status == 0
        return result

    monkeypatch.setattr(context, "extract", _REAL_EXTRACT)
    monkeypatch.setattr(plan, "propose", _REAL_PROPOSE)
    monkeypatch.setattr(triage, "_rpc", rpc)
    d.send("report", text, 1)
    d.step(2)
    assert scripts == ["social_extract.py", "social_plan.py"]
    assert d.effects() == [("leader.create", "apple_pending")]
    item = d.claim()
    assert item["due_ms"] == due and item["title"].startswith("落实")
    assert len(d.reports) == 1 and text not in d.reports[0]["text"]
