"""Synthetic WebSocket intake, two-stage decisions and isolated audit replay."""

from types import SimpleNamespace

import pytest
from test_wechat_listener import KEY, START, drain, message

from beeper_personal import social_audit as audit
from beeper_personal import social_context as context
from beeper_personal import social_lifecycle as life
from beeper_personal import social_plan as plan
from beeper_personal import social_replay as replay
from beeper_personal import social_triage as triage
from beeper_personal.followup_store import connect

pytest_plugins = ("test_wechat_listener",)
PAST = ["课程分组那份还需要整理", "附录和正文已经拆开了"]
NEW = [
    "能把课件资料给我吗？",
    "是上次讨论的那份",
    "附录暂时不用",
    "小组里还差一份",
    "麻烦你明天下午三点前把资料发给我",
]
MATERIAL = {"event": "material_request", "action": "task.suggest_material", "hook": "suggest_task"}
PLAN = {"event": "plan_confirm", "action": "task.plan", "hook": "open_plan"}
SUMMARY = "同学补充了资料需求和时限，建议留意。"


@pytest.fixture
def conversation(ctx, tmp_path, monkeypatch):
    archive, api, sync, now, person = ctx
    db = archive.db
    with db:
        db.execute("DELETE FROM person_tags")
        db.execute("INSERT INTO person_tags VALUES(?,'classmate',0)", (person,))
        db.execute("INSERT INTO person_subscriptions VALUES(?,'plan_confirm',1,0)", (person,))

    def clock():
        return now[0] * 1000

    def add(mid, text, sec, owner=False):
        now[0] = START + sec
        row = message(mid, text, sec, isSender=owner, senderID="self" if owner else "friend")
        api.items.insert(0, row)
        sync.inbox.notify(KEY, [mid])
        archive.upsert(KEY, [row])
        drain(sync)
        return db.execute("SELECT msg_pk FROM messages WHERE id=?", (mid,)).fetchone()[0]

    def unexpected_rpc(*args, **kwargs):
        pytest.fail("Unexpected inference or delivery outside mocks")

    monkeypatch.setattr(triage, "_rpc", unexpected_rpc)
    background = [add(f"owner{i}", text, 360 + i, True) for i, text in enumerate(PAST)]
    triage.enable(db, (START + 2800) * 1000)
    turns = [add(f"peer{i}", text, 3000 + i * 3) for i, text in enumerate(NEW)]
    calls = []

    def extract(payload):
        pk = payload["msg_pk"]
        calls.append(("extract", pk))
        assert not db.in_transaction
        assert [m["msg_pk"] for m in payload["messages"]] == background + turns[: turns.index(pk) + 1]
        if pk not in (turns[0], turns[-1]):
            return []
        ref = payload["open_events"][0]["id"] if pk == turns[-1] else None
        return [
            {
                "kind": "material",
                "phase": "requested",
                "ref": ref,
                "due_ms": None,
                "evidence": [*background, pk],
            }
        ]

    def propose(payload, facts):
        pk = payload["msg_pk"]
        calls.append(("propose", pk))
        assert not db.in_transaction
        assert set(payload) == {"msg_pk", "messages", "open_events"}
        assert bool(facts) == (pk in (turns[0], turns[-1]))
        last = pk == turns[-1]
        return {
            "topic": "课程资料",
            "summary": SUMMARY if last else "同学提出资料请求。" if facts else "同学补充前文信息。",
            "evidence": [m["msg_pk"] for m in payload["messages"]],
            "intent": "followup" if facts else "observe",
            "report": "deadline" if last else "none",
            "routes": [PLAN] if last else [MATERIAL] if facts else [],
        }

    monkeypatch.setattr(context, "extract", extract)
    monkeypatch.setattr(plan, "propose", propose)
    for _ in turns:
        assert life.analyze_one(db, clock=clock)
    assert not life.analyze_one(db, clock=clock)
    expected = [(stage, pk) for pk in turns for stage in ("extract", "propose")]
    assert calls == expected
    return SimpleNamespace(
        db=db,
        archive=archive,
        sync=sync,
        person=person,
        turns=turns,
        background=background,
        path=tmp_path / "archive.sqlite3",
        clock=clock,
        calls=calls,
        expected=expected,
    )


def check_chain(c, mode):
    page = audit.inspect(c.db, mode)
    assert not page["automatic_writes"]
    assert [r["msg_pk"] for r in page["records"]] == c.turns[::-1]
    detail = page["detail"]
    assert detail["engine"] == detail["fact_engine"] == "model"
    assert [m["text"] for m in detail["context"]] == PAST + NEW
    assert [m["direction"] for m in detail["context"]] == ["owner"] * 2 + ["peer"] * 5
    assert [m["msg_pk"] for m in detail["context"] if m["historical"]] == c.background
    assert [m["msg_pk"] for m in detail["context"] if m["current"]] == c.turns[-1:]
    (event,) = detail["events"]
    assert event["kind"] == "material" and event["phase"] == "requested"
    assert event["id"] == detail["before"][0]["id"] == detail["facts"][0]["ref"]
    assert event["evidence"] == [c.turns[0], c.turns[-1]]
    assert detail["proposal"]["evidence"] == c.background + c.turns
    assert detail["proposal"]["routes"] == [PLAN]
    assert page["records"][0]["intent"] == detail["proposal"]["intent"]
    assert detail["policy"]["mode"] == "notify_only" and not detail["policy"]["grants"]
    actions = {a["hook"]: a for a in detail["actions"]}
    for hook in ("open_plan", "reply.create", "eventkit.create"):
        assert actions[hook]["status"] == "blocked" and actions[hook]["reason"]
    assert actions["social_report"]["status"] == ("blocked" if mode == "replay" else "pending")
    return detail


def test_triage_reuses_live_plan_without_granting_classmate_permissions(conversation):
    c = conversation
    for _ in c.turns:
        assert triage.decide_one(c.db, clock=c.clock)
        drain(c.sync)
    assert not triage.decide_one(c.db, clock=c.clock) and c.calls == c.expected
    assert [
        tuple(r) for r in c.db.execute("SELECT state,reason,notice FROM social_triage ORDER BY msg_pk")
    ] == [("decided", "none", "none")] * 4 + [("decided", "deadline", "pending")]
    check_chain(c, "live")
    for table in (
        "social_effects",
        "social_windows",
        "followups",
        "action_runs",
        "timer_jobs",
        "reminder_links",
    ):
        assert not c.db.execute(f"SELECT 1 FROM {table}").fetchone()
    assert c.db.execute("SELECT count(*) FROM social_events").fetchone()[0] == 1
    assert c.db.execute("SELECT count(*) FROM social_revisions").fetchone()[0] == 1


def test_replay_publishes_references_only_and_never_enters_dispatch(conversation, monkeypatch):
    c = conversation
    with pytest.raises(ValueError):
        life.analyze_one(c.db, clock=c.clock, replay=True)
    baseline = list(c.db.iterdump())
    original = plan.propose

    def different_recommendation(payload, facts):
        proposal = original(payload, facts)
        if payload["msg_pk"] == c.turns[-1]:
            proposal["report"] = "notice"
        return proposal

    monkeypatch.setattr(plan, "propose", different_recommendation)
    with connect(c.path) as source:
        with pytest.raises(ValueError):
            replay.run(source, c.background, c.turns[::-1])
        with pytest.raises(ValueError):
            replay.run(source, [], c.background + c.turns)
        results = replay.run(source, c.background, c.turns)
    assert list(c.db.iterdump()) == baseline
    assert c.calls == c.expected * 2
    assert [pk for pk, _ in results] == c.turns
    assert [len(r["context"]) for _, r in results] == [3, 4, 5, 6, 7]
    for _ in range(2):
        replay.publish(c.db, results)
        assert audit.inspect(c.db)["available"] == {"live": 5, "replay": 5}
    assert [
        line
        for line in c.db.iterdump()
        if not line.startswith('INSERT INTO "social_audits" VALUES(') or "'replay'" not in line
    ] == baseline
    detail = check_chain(c, "replay")
    assert detail["original"]["context_count"] == 7 and detail["original"]["effects"] == 0
    stored = str([r[0] for r in c.db.execute("SELECT data FROM social_audits")])
    assert all(text not in stored for text in PAST + NEW)
    reduced = audit.summaries(c.db, c.person, pk=c.turns[-1])
    assert {r["mode"] for r in reduced} == {"live", "replay"}
    assert all(r["historical_count"] == 2 and r["context_count"] == 7 for r in reduced)
    assert all(text not in str(reduced) for text in [*PAST, *NEW, SUMMARY])
    assert detail["proposal"]["report"] == "notice"
    for _ in c.turns:
        assert triage.decide_one(c.db, clock=c.clock)
        drain(c.sync)
    assert (
        c.db.execute("SELECT reason FROM social_triage WHERE msg_pk=?", (c.turns[-1],)).fetchone()[0]
        == "deadline"
    )
    assert c.calls == c.expected * 2


@pytest.mark.parametrize("mid,text", [("owner0", PAST[0]), ("peer3", NEW[3])])
def test_withdrawal_redacts_both_modes_and_invalidates_pending_plan(conversation, mid, text):
    c = conversation
    with connect(c.path) as source:
        results = replay.run(source, c.background, c.turns)
    replay.publish(c.db, results)
    pk = c.db.execute("SELECT msg_pk FROM messages WHERE id=?", (mid,)).fetchone()[0]
    c.archive.delete(KEY, [mid])
    with pytest.raises(ValueError):
        replay.publish(c.db, results)
    for mode in ("live", "replay"):
        page = audit.inspect(c.db, mode, c.turns[-1])
        redacted = [m for m in page["detail"]["context"] if m["redacted"]]
        assert len(redacted) == 1 and redacted[0]["text"] == ""
        assert redacted[0]["msg_pk"] == pk
        assert text not in str(page) and SUMMARY not in str(page)
    for _ in set(c.turns) - {pk}:
        assert triage.decide_one(c.db, clock=c.clock)
        drain(c.sync)
    assert (
        c.db.execute("SELECT state FROM social_triage WHERE msg_pk=?", (c.turns[-1],)).fetchone()[0]
        == "skipped"
    )
    assert not c.db.execute("SELECT 1 FROM social_triage WHERE notice='pending'").fetchone()
